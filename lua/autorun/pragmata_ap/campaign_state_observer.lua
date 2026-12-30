-- pragmata_ap.campaign_state_observer: read-only reader for the observer's `campaign_state`
-- section (game-clear evidence for the AP goal).
--
-- Loading performs no SDK call, IO, hook or callback. observer.lua calls M.read() only while
-- its campaign_state switch is enabled.
--
-- app.CampaignManager exposes its data as property getters. At runtime an auto-property may
-- surface as a field `Name` or `<Name>k__BackingField`: each wanted value is looked up under
-- exactly those two spellings, and its metadata (owner, type, static, literal) is validated
-- before the value is read. Anything absent, ambiguous or mismatched is reported in
-- `unresolved`; getters are never called. Raw field reads only, one pcall, ~1 s throttle.
--
-- Output:
--   { schema = "pragmata.campaign_state/1", known = bool, read_sequence = int|nil,
--     reads = int, error_count = int,
--     fields = { total_clear_count, ngp_cleared, cp_cleared, campaign_hash, sub_mode_hash,
--                inherit_mode_hash, playthrough_count   -- only the resolved ones },
--     unresolved = { "total_clear_count", ... } }
-- known=false means the singleton/read failed: fields and unresolved are both empty.

local M = {}

M.SCHEMA = "pragmata.campaign_state/1"
M.READ_INTERVAL = 1.0
local MANAGER = "app.CampaignManager"
local U32, I32 = 4294967295, 2147483647

-- key, property name, type, kind
local WANTED = {
    { "total_clear_count", "TotalCampaignClearCount", "System.Int32", "i32" },
    { "ngp_cleared", "isNewGamePlusCleared", "System.Boolean", "bool" },
    { "cp_cleared", "isContinuePlusCleared", "System.Boolean", "bool" },
    { "campaign_hash", "CurrentCampaignHash", "System.UInt32", "u32" },
    { "sub_mode_hash", "CurrentCampaignSubModeHash", "System.UInt32", "u32" },
    { "inherit_mode_hash", "CurrentCampaignInheritModeHash", "System.UInt32", "u32" },
    { "playthrough_count", "CurrentCampaignPlaythroughCount", "System.Int32", "i32" },
}
local FIELDS_ORDER = {}
for i, w in ipairs(WANTED) do FIELDS_ORDER[i] = w[1] end

local util = require("pragmata_ap.util")
local name = util.type_name
local receiver = util.receiver

local seq_or_nil = util.seq_or_nil

local _stats = { reads = 0, errors = 0, last_error = nil }
local _cache = nil

function M.reset()
    _stats = { reads = 0, errors = 0, last_error = nil }
    _cache = nil
end

function M.stats()
    return { reads = _stats.reads, errors = _stats.errors, last_error = _stats.last_error }
end

local BLOCK_ORDER = { "schema", "known", "read_sequence", "reads", "error_count", "fields",
    "unresolved" }

local function new_block(read_sequence)
    return { schema = M.SCHEMA, known = false, read_sequence = seq_or_nil(read_sequence),
        reads = _stats.reads, error_count = _stats.errors,
        fields = { __order = {} }, unresolved = {}, __order = BLOCK_ORDER }
end

function M.unknown_block(read_sequence)
    return new_block(read_sequence)
end

local function due(now)
    if _cache == nil then return true end
    if type(now) ~= "number" or now ~= now then return true end
    local at = _cache.at
    return at == nil or now < at or now - at >= M.READ_INTERVAL
end

-- Exact-metadata lookup of one property under its two allowed spellings.
local function resolve(td, prop, t)
    local plain, backing = td:get_field(prop), td:get_field("<" .. prop .. ">k__BackingField")
    if plain ~= nil and backing ~= nil then return nil end        -- ambiguous
    local f = plain or backing
    if f == nil then return nil end
    local n = f:get_name()
    if (n ~= prop and n ~= "<" .. prop .. ">k__BackingField")
        or name(f:get_declaring_type()) ~= MANAGER or name(f:get_type()) ~= t
        or f:is_static() ~= false or f:is_literal() ~= false then return nil end
    return f
end

local function do_read(sdk, block)
    local td = sdk.find_type_definition(MANAGER)
    if name(td) ~= MANAGER then error("type mismatch") end
    local resolved, unresolved = {}, {}
    for _, w in ipairs(WANTED) do
        local f = resolve(td, w[2], w[3])
        if f then resolved[#resolved + 1] = { w, f } else unresolved[#unresolved + 1] = w[1] end
    end
    local manager = sdk.get_managed_singleton(MANAGER)
    receiver(manager, MANAGER)
    local values = {}
    for _, rf in ipairs(resolved) do
        local w, f = rf[1], rf[2]
        local v = f:get_data(manager)
        if w[4] == "bool" then
            if type(v) ~= "boolean" then error("invalid Boolean: " .. w[1]) end
        else
            local max = (w[4] == "u32") and U32 or I32
            if type(v) ~= "number" or v ~= v or v < 0 or v > max or v ~= math.floor(v) then
                error("invalid integer: " .. w[1])
            end
        end
        values[w[1]] = v
    end
    local order = {}
    local fields = { __order = order }
    for _, k in ipairs(FIELDS_ORDER) do
        if values[k] ~= nil then fields[k] = values[k]; order[#order + 1] = k end
    end
    block.known = true
    block.fields = fields
    block.unresolved = unresolved
end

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
