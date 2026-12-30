-- pragmata_ap.enhance_levels_observer: read-only reader for the observer's `enhance_levels`
-- section: perk_id -> `_Level` / `_Unlock` of every owned perk (abilities, nodes, suit and
-- hacking firmware), so a perk-level purchase shows up as a level increase.
--
-- Loading performs no SDK call, IO, hook or callback. observer.lua calls M.read() only while
-- its enhance_levels switch is enabled (default off).
--
-- Read path (fields only):
--   app.EnhanceManager (singleton) -> _EquipmentPerkMainGame : app.EquipmentPerk
--   -> _PossessionPerkDict : Dictionary<uint, app.PossessionPerkUnit>
--   -> _entries[i] (Entry struct: hashCode/key/value; hashCode < 0 = free slot)
--   -> value._ID / _Level / _Unlock
-- Dictionary internals (_entries/_count/_version, Entry key/value/hashCode) are read as plain
-- fields after owner/type/static/literal metadata validation. No method calls (no
-- getPerkLevel/isUnlock), no setters, no hooks, and the game's reader/writer lock is not
-- taken, so a dictionary that changes during the read (_count/_version/_entries) drops the
-- block. If the internals cannot be read safely the block is known=false with last_error.
-- Bounded: _count <= MAX_ENTRIES (512). Raw values only: no level offset is applied.
--
-- Throttle: one real read per READ_INTERVAL seconds; the last block is re-emitted in between.
--
-- Output:
--   { schema = "pragmata.enhance_levels/1", known, version = int|nil (Dictionary _version),
--     read_sequence, reads, error_count, last_error = string|nil (<=256 chars),
--     resolved_names = string|nil (<=512; which type spellings resolved, diagnostic),
--     perks_total = int|nil,
--     perks = { { perk_id = uint32, level = int32, unlocked = bool }, ... } (by perk_id) }
-- known=false means the read failed (perks empty): the state is unknown, not "no perks".

local M = {}

M.SCHEMA = "pragmata.enhance_levels/1"
M.READ_INTERVAL = 1.0
M.MAX_ENTRIES = 512
local MANAGER = "app.EnhanceManager"
local PERK = "app.EquipmentPerk"
local UNIT = "app.PossessionPerkUnit"
local DICT = "System.Collections.Generic.Dictionary`2<System.UInt32,app.PossessionPerkUnit>"
local ENTRY = "System.Collections.Generic.Dictionary`2.Entry<System.UInt32,app.PossessionPerkUnit>"
local ASM = ", System.Private.CoreLib, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null"
local QUALIFIED = "System.Collections.Generic.Dictionary`2.Entry[[System.UInt32" .. ASM
    .. "],[app.PossessionPerkUnit" .. ASM .. "]]"
local I32, U32 = 2147483647, 4294967295

local function name(td, what)
    if td == nil then error("missing type: " .. tostring(what)) end
    return td:get_full_name()
end
local function receiver(o, t)
    if o == nil then error("absent receiver: " .. t) end
    if name(o:get_type_definition(), "receiver type of " .. t) ~= t then error("receiver mismatch: " .. t) end
end
local function integer(v, min, max)
    if type(v) ~= "number" or v ~= v or v < min or v > max or v ~= math.floor(v) then
        error("invalid integer")
    end
    return v
end
-- First candidate spelling that find_type_definition resolves. Returns its reported full name
-- (used as the owner/receiver name from then on) and records it for the block.
local _resolved = {}
local function resolve(sdk, what, cands)
    for _, c in ipairs(cands) do
        local ok, td = pcall(sdk.find_type_definition, c)
        if ok and td ~= nil then
            local full = td:get_full_name()
            _resolved[#_resolved + 1] = what .. "=" .. tostring(full)
            return full
        end
    end
    error("missing type: " .. what .. " (tried " .. table.concat(cands, " | ") .. ")")
end
local function field(sdk, owner, n, t)
    local td = sdk.find_type_definition(owner)
    if name(td, "owner " .. owner) ~= owner then error("owner mismatch: " .. owner) end
    local f = td:get_field(n)
    if f == nil then error("missing field: " .. owner .. "." .. n) end
    if f:get_name() ~= n or name(f:get_declaring_type(), "declaring type of " .. owner .. "." .. n) ~= owner
        or f:is_static() ~= false or f:is_literal() ~= false then
        error("field metadata mismatch: " .. owner .. "." .. n)
    end
    local ft = name(f:get_type(), "field type of " .. owner .. "." .. n)
    local okt = false
    if type(t) == "table" then
        for _, c in ipairs(t) do if ft == c then okt = true end end
    else
        okt = (ft == t)
    end
    if not okt then error("field metadata mismatch: " .. owner .. "." .. n .. " type=" .. ft) end
    return f, ft
end
local function read(f, o, t) receiver(o, t); return f:get_data(o) end

local util = require("pragmata_ap.util")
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
    "last_error", "resolved_names", "perks_total", "perks" }
local ROW_ORDER = { "perk_id", "level", "unlocked" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, version = nil, read_sequence = seq_or_nil(read_sequence),
        reads = _stats.reads, error_count = _stats.errors, last_error = _stats.last_error, resolved_names = nil,
        perks_total = nil, perks = {}, __order = BLOCK_ORDER }
end

function M.unknown_block(read_sequence) return new_block(read_sequence) end

local function due(now)
    if _cache == nil then return true end
    if type(now) ~= "number" or now ~= now then return true end
    local at = _cache.at
    return at == nil or now < at or now - at >= M.READ_INTERVAL
end

local function do_read(sdk, block)
    _resolved = {}
    local MGR = resolve(sdk, "manager", { MANAGER })
    local PRK = resolve(sdk, "perk", { PERK })
    local UNT = resolve(sdk, "unit", { UNIT })
    local DCT = resolve(sdk, "dict", { DICT, (string.gsub(DICT, ",", ", ")) })
    local perkf = field(sdk, MGR, "_EquipmentPerkMainGame", PRK)
    local dictf = field(sdk, PRK, "_PossessionPerkDict", DCT)
    local countf = field(sdk, DCT, "_count", "System.Int32")
    local versionf = field(sdk, DCT, "_version", "System.Int32")
    local entriesf = sdk.find_type_definition(DCT):get_field("_entries")
    if entriesf == nil or entriesf:get_name() ~= "_entries"
        or name(entriesf:get_declaring_type(), "declaring type of dict._entries") ~= DCT
        or entriesf:is_static() ~= false or entriesf:is_literal() ~= false then
        error("field metadata mismatch: " .. DCT .. "._entries")
    end
    local entries_t = name(entriesf:get_type(), "type of dict._entries")
    local entry_base = string.match(entries_t, "^(.*)%[%]$")
    if entry_base == nil or not string.find(entry_base, "Entry", 1, true)
        or not string.find(entry_base, "System.UInt32", 1, true) or not string.find(entry_base, UNT, 1, true) then
        error("unexpected _entries type: " .. string.sub(entries_t, 1, 120))
    end
    _resolved[#_resolved + 1] = "entries_type=" .. string.sub(entries_t, 1, 120)
    local entry_t = resolve(sdk, "entry", { ENTRY, entry_base, QUALIFIED })
    local keyf = field(sdk, entry_t, "key", "System.UInt32")
    local valuef = field(sdk, entry_t, "value", UNT)
    -- .NET Core layout: hashCode UInt32 + next Int32 (free slot = next < -1).
    -- Older layout: hashCode Int32 (free slot = hashCode < 0).
    local hashf, hash_t = field(sdk, entry_t, "hashCode", { "System.UInt32", "System.Int32" })
    local core_layout = (hash_t == "System.UInt32")
    local nextf = field(sdk, entry_t, "next", "System.Int32")
    local idf = field(sdk, UNT, "_ID", "System.UInt32")
    local levelf = field(sdk, UNT, "_Level", "System.Int32")
    local unlockf = field(sdk, UNT, "_Unlock", "System.Boolean")
    block.resolved_names = string.sub(table.concat(_resolved, ";"), 1, 512)

    local manager = sdk.get_managed_singleton(MANAGER)
    local perk = read(perkf, manager, MGR)
    local dict = read(dictf, perk, PRK)
    local count = integer(read(countf, dict, DCT), 0, M.MAX_ENTRIES)
    local version = integer(read(versionf, dict, DCT), 0, I32)
    local entries = read(entriesf, dict, DCT)
    if count > 0 or entries ~= nil then
        receiver(entries, entries_t)
        if integer(entries:get_size(), 0, I32) < count then error("dictionary capacity mismatch") end
    end
    local rows, seen = {}, {}
    for i = 0, count - 1 do
        local e = entries:get_element(i)
        if e == nil then error("absent entry") end
        local is_free
        if core_layout then
            is_free = integer(read(nextf, e, entry_t), -I32 - 1, I32) < -1
        else
            is_free = integer(read(hashf, e, entry_t), -I32 - 1, I32) < 0
        end
        if not is_free then
            local key = integer(read(keyf, e, entry_t), 0, U32)
            local unit = read(valuef, e, entry_t)
            local id = integer(read(idf, unit, UNT), 0, U32)
            if id ~= key then error("entry key/_ID mismatch") end
            local unlocked = read(unlockf, unit, UNT)
            if type(unlocked) ~= "boolean" then error("unknown unlock flag") end
            if seen[id] then error("duplicate perk id") end
            seen[id] = true
            rows[#rows + 1] = { perk_id = id, level = integer(read(levelf, unit, UNT), -I32 - 1, I32),
                unlocked = unlocked, __order = ROW_ORDER }
        end
    end
    if read(perkf, manager, MGR) ~= perk or read(dictf, perk, PRK) ~= dict
        or read(entriesf, dict, DCT) ~= entries or read(countf, dict, DCT) ~= count
        or read(versionf, dict, DCT) ~= version then error("perk dictionary changed during read") end
    table.sort(rows, function(a, b) return a.perk_id < b.perk_id end)
    block.known = true
    block.version = version
    block.perks = rows
    block.perks_total = #rows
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
        if #_resolved > 0 then block.resolved_names = string.sub(table.concat(_resolved, ";"), 1, 512) end
    end
    block.reads, block.error_count, block.last_error = _stats.reads, _stats.errors, _stats.last_error
    _cache = { block = block, at = (type(now) == "number" and now == now) and now or nil }
    return block
end

return M
