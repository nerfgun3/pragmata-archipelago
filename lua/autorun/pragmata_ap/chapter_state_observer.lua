-- pragmata_ap.chapter_state_observer: read-only reader for the observer's `chapter_state` section
-- (boss and chapter progress evidence).
--
-- Loading performs no SDK call, IO, hook or callback. observer.lua calls M.read() only while its
-- chapter_state switch is enabled.
--
-- Read path (fields only): app.ChapterManager._ChapterFlagContextsDict :
-- Dictionary<UInt32, app.ChapterFlagContext>. Owner/type/static/literal field metadata is validated before
-- any value read, and the receiver type is checked on every get_data. No getters, no setters.
--
-- Throttle: at most one real read per READ_INTERVAL seconds (caller clock `now`; a backwards clock also
-- counts as due). Between reads the last block is re-emitted unchanged, so its `read_sequence` stays the
-- sequence of the poll that really read it (older than the snapshot's: the bridge treats that as not fresh).
--
-- Output (all values primitives; bounded: <= MAX_CONTEXTS contexts, <= FLAG_BUDGET flags):
--   { schema = "pragmata.chapter_state/1", known = bool, version = int|nil,
--     incomplete = bool, truncated = bool, read_sequence = int|nil,
--     reads = int, error_count = int, contexts_total = int|nil, digest = "8hex"|nil,
--     contexts = { { chapter_hash, status_hash, started, cleared, failed, flag_count,
--                    flags = "0101..." (index-ordered, '1' = true), guid_digest = "8hex" } } }
-- known=false means the read failed (contexts empty, version nil, incomplete true): the state is unknown,
-- not "no chapters". incomplete: some context had no progress array. truncated: the flag budget stopped the
-- scan early.
-- guid_digest/digest: h = (h*31 + byte) % 2^32 over every lowercase GUID string followed by "\n" (per
-- context: its flags in index order; global: all contexts' GUIDs in emission order), so a change of the
-- index -> GUID mapping is detectable.

local M = {}

M.SCHEMA = "pragmata.chapter_state/1"
M.READ_INTERVAL = 1.0
M.MAX_CONTEXTS = 128
M.FLAG_BUDGET = 4096
local MAX_FLAGS_PER_CONTEXT = 1024
local MANAGER = "app.ChapterManager"
local CONTEXT = "app.ChapterFlagContext"
local PROGRESS = CONTEXT .. ".ChapterProgressFlag"
local FLAG = "app.ChapterFlagID"
local DICT = "System.Collections.Generic.Dictionary`2<System.UInt32," .. CONTEXT .. ">"
local ENTRY = "System.Collections.Generic.Dictionary`2.Entry<System.UInt32," .. CONTEXT .. ">"
local ASM = ", System.Private.CoreLib, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null"
local QUALIFIED = "System.Collections.Generic.Dictionary`2.Entry[[System.UInt32" .. ASM
    .. "],[" .. CONTEXT .. ASM .. "]][]"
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
local function read(f, o, t) receiver(o, t); return f:get_data(o) end
local function unique(sdk, owner, t)
    local td = sdk.find_type_definition(owner)
    if name(td) ~= owner then error("type mismatch") end
    local found
    local fields = td:get_fields()
    if type(fields) ~= "table" and type(fields) ~= "userdata" then error("field metadata unavailable") end
    for i, f in ipairs(fields) do
        if i > 64 then error("metadata truncated") end
        local static, literal = f:is_static(), f:is_literal()
        if type(static) ~= "boolean" or type(literal) ~= "boolean" then error("unknown field flags") end
        if name(f:get_declaring_type()) == owner and name(f:get_type()) == t and not static and not literal then
            if found then error("ambiguous field type on " .. owner) end
            found = f
        end
    end
    if not found then error("unique field missing: " .. owner .. " -> " .. t) end
    return found
end
-- An auto-property may surface as `Name` or `<Name>k__BackingField`: accept only those two
-- spellings, validate before reading values, and refuse ambiguity.
local function facade_field(sdk, owner, property, t)
    local td = sdk.find_type_definition(owner)
    if name(td) ~= owner then error("type mismatch") end
    local fields = td:get_fields()
    if type(fields) ~= "table" and type(fields) ~= "userdata" then error("metadata unavailable") end
    local chosen
    for i, f in ipairs(fields) do
        if i > 64 then error("facade metadata truncated") end
        local n = f:get_name()
        if n == property or n == "<" .. property .. ">k__BackingField" then
            if chosen then error("ambiguous facade field: " .. property) end
            chosen = field(sdk, owner, n, t)
        end
    end
    if not chosen then error("facade field unavailable: " .. property) end
    return chosen
end

local function hash_step(h, s)
    for i = 1, #s do h = (h * 31 + s:byte(i)) % MOD end
    return h
end

local seq_or_nil = util.seq_or_nil

local _stats = { reads = 0, errors = 0, last_error = nil }
local _cache = nil       -- { block = table, at = number|nil }
-- Caches (the output is identical with or without them; see do_read), plain numbers and strings only:
--  _meta: validated field/type metadata, valid for one `sdk` table; stored only after full validation.
--  _ctx_cache: per dictionary key, the progress array address, each FlagID address, its rendered GUID string
--         and digests. A string is reused only while the flag's id address is unchanged; flag bools are
--         always re-read. No managed object is kept across reads.
--  Bounded (<= MAX_CONTEXTS entries, <= FLAG_BUDGET strings); dropped on any error, on a dictionary
--  version/count change, on a scene generation change (read's 5th argument), on M.reset, and on every
--  CTX_REFRESH-th real read.
local _meta = nil
local _ctx_cache, _ctx_reads, _ctx_gen = {}, 0, nil
local CTX_REFRESH = 5

local function addr(o)
    local ok, a = pcall(function() return o:get_address() end)
    if ok and type(a) == "number" then return a end
    return nil
end

function M.reset()
    _stats = { reads = 0, errors = 0, last_error = nil }
    _cache = nil
    _meta = nil
    _ctx_cache, _ctx_reads, _ctx_gen = {}, 0, nil
end

function M.stats()
    return { reads = _stats.reads, errors = _stats.errors, last_error = _stats.last_error }
end

local BLOCK_ORDER = { "schema", "known", "version", "incomplete", "truncated", "read_sequence",
    "reads", "error_count", "contexts_total", "digest", "contexts" }
local CONTEXT_ORDER = { "chapter_hash", "status_hash", "started", "cleared", "failed",
    "flag_count", "flags", "guid_digest" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, version = nil, incomplete = true, truncated = false,
        read_sequence = seq_or_nil(read_sequence), reads = _stats.reads, error_count = _stats.errors,
        contexts_total = nil, digest = nil, contexts = {}, __order = BLOCK_ORDER }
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

local function resolve_meta(sdk)
    local m = {}
    m.dictf = field(sdk, MANAGER, "_ChapterFlagContextsDict", DICT)
    m.countf = field(sdk, DICT, "_count", "System.Int32")
    m.freef = field(sdk, DICT, "_freeCount", "System.Int32")
    m.versionf = field(sdk, DICT, "_version", "System.Int32")
    local ef = sdk.find_type_definition(DICT):get_field("_entries")
    if ef == nil then error("dictionary entries metadata missing") end
    m.array_type = name(ef:get_type())
    if m.array_type ~= ENTRY .. "[]" and m.array_type ~= QUALIFIED then error("unexpected entry array") end
    m.entriesf = field(sdk, DICT, "_entries", m.array_type)
    m.codef = field(sdk, ENTRY, "hashCode", "System.UInt32")
    m.keyf = field(sdk, ENTRY, "key", "System.UInt32")
    m.valuef = field(sdk, ENTRY, "value", CONTEXT)
    m.chapterf = facade_field(sdk, CONTEXT, "ChapterIDHash", "System.UInt32")
    m.statusf = facade_field(sdk, CONTEXT, "CurrentStatusHash", "System.UInt32")
    m.progressf = field(sdk, CONTEXT, "_ProgressFlags", PROGRESS .. "[]")
    m.startedf = facade_field(sdk, CONTEXT, "StartedCount", "System.Int32")
    m.clearedf = facade_field(sdk, CONTEXT, "ClearedCount", "System.Int32")
    m.failedf = facade_field(sdk, CONTEXT, "FailedCount", "System.Int32")
    m.flagidf = unique(sdk, PROGRESS, FLAG)
    m.boolf = unique(sdk, PROGRESS, "System.Boolean")
    m.guidf = field(sdk, FLAG, "_Guid", "System.Guid")
    return m
end

-- (h * P + c) % 2^32 without exceeding 2^53 (h, P, c < 2^32): splits h into 16-bit halves.
local function mulmod_add(h, P, c)
    local lo = h % 65536
    local hi = (h - lo) / 65536
    return (((hi * P) % 65536) * 65536 + lo * P + c) % MOD
end

local function do_read(sdk, guid_string, block, gen)
    if _meta == nil or _meta.sdk ~= sdk then
        local m = resolve_meta(sdk)
        m.sdk = sdk
        _meta = m
    end
    local m = _meta
    local dictf, countf, freef, versionf = m.dictf, m.countf, m.freef, m.versionf
    local array_type, entriesf, codef, keyf, valuef = m.array_type, m.entriesf, m.codef, m.keyf, m.valuef
    local chapterf, statusf, progressf = m.chapterf, m.statusf, m.progressf
    local startedf, clearedf, failedf = m.startedf, m.clearedf, m.failedf
    local flagidf, boolf, guidf = m.flagidf, m.boolf, m.guidf
    if type(guid_string) ~= "function" then error("GUID reader unavailable") end

    local manager = sdk.get_managed_singleton(MANAGER)
    local dict = read(dictf, manager, MANAGER)
    local count = integer(read(countf, dict, DICT), 0, M.MAX_CONTEXTS)
    if read(freef, dict, DICT) ~= 0 then error("removed dictionary entries unsupported") end
    local version = integer(read(versionf, dict, DICT), 0, I32)
    local entries = read(entriesf, dict, DICT)
    if count > 0 or entries ~= nil then
        receiver(entries, array_type)
        if integer(entries:get_size(), 0, I32) < count then error("entry capacity mismatch") end
    end
    _ctx_reads = _ctx_reads + 1
    if _ctx_gen ~= gen or gen == nil then _ctx_cache, _ctx_reads, _ctx_gen = {}, 1, gen end
    if _ctx_reads > CTX_REFRESH or _ctx_cache.version ~= version or _ctx_cache.count ~= count then
        _ctx_cache = { version = version, count = count }
        _ctx_reads = 1
    end
    local new_cache = { version = version, count = count }
    local keys, guids = {}, {}
    local budget, absent, truncated = 0, 0, false
    local global = 0
    local contexts = {}
    for i = 0, count - 1 do
        local entry = entries:get_element(i)
        local code = integer(read(codef, entry, ENTRY), 0, U32)
        local key = integer(read(keyf, entry, ENTRY), 0, U32)
        if keys[key] then error("duplicate context key") end
        keys[key] = true
        local ctx = read(valuef, entry, ENTRY)
        local chapter = integer(read(chapterf, ctx, CONTEXT), 0, U32)
        local status = integer(read(statusf, ctx, CONTEXT), 0, U32)
        local started = integer(read(startedf, ctx, CONTEXT), 0, I32)
        local cleared = integer(read(clearedf, ctx, CONTEXT), 0, I32)
        local failed = integer(read(failedf, ctx, CONTEXT), 0, I32)
        local flags = read(progressf, ctx, CONTEXT)
        local bits, n, cd = {}, 0, 0
        local cached = _ctx_cache[key]
        local ids, strs, allhit = {}, {}, true
        local faddr
        local ctxP = 1
        if flags == nil then
            absent = absent + 1
        else
            receiver(flags, PROGRESS .. "[]")
            n = integer(flags:get_size(), 0, MAX_FLAGS_PER_CONTEXT)
            faddr = addr(flags)
            if budget + n > M.FLAG_BUDGET then
                truncated = true
                break                       -- never describe a partial context
            end
            for j = 0, n - 1 do
                local flag = flags:get_element(j)
                local id = read(flagidf, flag, PROGRESS)
                local value = read(boolf, flag, PROGRESS)
                if type(value) ~= "boolean" then error("unknown flag Boolean") end
                local str
                local iaddr = faddr ~= nil and addr(id) or nil
                if iaddr ~= nil and cached ~= nil and cached.fa == faddr and cached.n == n
                    and cached.ids[j + 1] == iaddr then
                    str = cached.strs[j + 1]
                else
                    allhit = false
                    local g = read(guidf, id, FLAG)
                    receiver(g, "System.Guid")
                    str = guid_string(g)
                    if type(str) ~= "string" or not str:match(
                        "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$") then
                        error("invalid GUID")
                    end
                    str = str:lower()
                end
                if guids[str] then error("duplicate progress GUID across contexts") end
                guids[str] = true
                ids[j + 1], strs[j + 1] = iaddr, str
                bits[#bits + 1] = value and "1" or "0"
            end
            if flags:get_size() ~= n then error("flag array changed") end
            if allhit and cached ~= nil and cached.cd ~= nil then
                cd, ctxP = cached.cd, cached.P
            else
                for j = 1, n do
                    local sj = strs[j] .. "\n"
                    cd = hash_step(cd, sj)
                    for _ = 1, #sj do ctxP = (ctxP * 31) % MOD end
                end
            end
            global = mulmod_add(global, ctxP, cd)
            if faddr ~= nil then
                new_cache[key] = { fa = faddr, n = n, ids = ids, strs = strs, cd = cd, P = ctxP }
            end
            budget = budget + n
        end
        if read(valuef, entry, ENTRY) ~= ctx or read(keyf, entry, ENTRY) ~= key
            or read(codef, entry, ENTRY) ~= code or read(progressf, ctx, CONTEXT) ~= flags
            or read(chapterf, ctx, CONTEXT) ~= chapter or read(statusf, ctx, CONTEXT) ~= status
            or read(startedf, ctx, CONTEXT) ~= started or read(clearedf, ctx, CONTEXT) ~= cleared
            or read(failedf, ctx, CONTEXT) ~= failed then error("context changed during read") end
        contexts[#contexts + 1] = { chapter_hash = chapter, status_hash = status, started = started,
            cleared = cleared, failed = failed, flag_count = n, flags = table.concat(bits),
            guid_digest = string.format("%08x", cd), __order = CONTEXT_ORDER }
    end
    if read(dictf, manager, MANAGER) ~= dict or read(entriesf, dict, DICT) ~= entries
        or read(countf, dict, DICT) ~= count or read(versionf, dict, DICT) ~= version
        or read(freef, dict, DICT) ~= 0 then error("dictionary changed") end
    _ctx_cache = new_cache
    block.known = true
    block.version = version
    block.contexts = contexts
    block.contexts_total = count
    block.digest = string.format("%08x", global)
    block.truncated = truncated
    block.incomplete = (absent > 0) or truncated
end

-- One throttled read. `guid_string`: function(System.Guid) -> canonical string|nil.
-- `read_sequence`: observer sequence of this poll (stamped only on a real read).
-- `now`: caller clock in seconds (spaces reads by READ_INTERVAL).
function M.read(sdk, guid_string, read_sequence, now, gen)
    if not due(now) then return _cache.block end
    _stats.reads = _stats.reads + 1
    local block = new_block(read_sequence)
    local ok, err = pcall(do_read, sdk, guid_string, block, gen)
    if not ok then
        _stats.errors = _stats.errors + 1
        _stats.last_error = string.sub(tostring(err), 1, 256)
        _ctx_cache, _ctx_reads = {}, 0
        block = new_block(read_sequence)
    end
    block.reads, block.error_count = _stats.reads, _stats.errors
    _cache = { block = block, at = (type(now) == "number" and now == now) and now or nil }
    return block
end

return M
