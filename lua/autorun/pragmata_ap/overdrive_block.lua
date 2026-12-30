-- pragmata_ap.overdrive_block: off-by-default story-ability gate (entry flag OVERDRIVE_GATE_ENABLED). It skips
-- the story's free grant of Overdrive 1908363473, Lim Eraser 3553535700, Cleanse 4251594225 and Deletion
-- Protocol 3372994762 while the runner says the ability is a pooled AP item the player does not own yet.
-- Story Scan stays vanilla.
-- Hooks app.ReinforceManager.purchase PRE, verified first (non-static, arity, types, code pointer equal to
-- PIN); anything unverified means no hook. Reads the runner's suppress_keys.json (story_ability_block_ids).
-- Writes observer.json block overdrive_block (schema pragmata.overdrive_block/2).
-- Safety: a missing, stale or invalid gate means nothing is blocked; our own AP delivery
-- (EnhanceManager.unlockPerk, never inside purchase) is never blocked; POST returns retval unchanged; a Lua
-- error faults the module (pass-through).

local M = {}

local SCHEMA        = "pragmata.overdrive_block/2"
local OVERDRIVE     = 1908363473   -- perk id 'Ability: Overdrive' (PerkSelector._ID)
-- watched story abilities (PerkSelector._ID); names key the per-perk counters
local STORY_PERKS   = { { id = 1908363473, name = "overdrive" }, { id = 3553535700, name = "lim_eraser" },
                        { id = 4251594225, name = "cleanse" }, { id = 3372994762, name = "deletion_protocol" } }
local STORY, PERK_NAMES = {}, {}                 -- id -> name; names in STORY_PERKS order
for i, p in ipairs(STORY_PERKS) do STORY[p.id], PERK_NAMES[i] = p.name, p.name end
local MAX_GATE_IDS  = 64                         -- story_ability_block_ids entries read at most
local ACTION_UNLOCK = 0x51A97B3C   -- base Unlock action passed by updatePurchaseCondition
-- session runner own-delivery marker (same as reward_gate)
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"
local RING_CAP      = 64
local EVENT_GAP     = 5.0          -- s
local KEY_CAP       = 256          -- remembered decision keys
local MAX_ERR       = 120
local TWO32         = 4294967296
-- The pin is the code pointer of purchase() on the supported game build.
local SPEC = { type = "app.ReinforceManager", sig = "purchase(System.UInt32, System.UInt32, System.Boolean)",
               params = { "^System%.UInt32$", "^System%.UInt32$", "^System%.Boolean$" }, ret = "^System%.Boolean$",
               declaring = "^app%.ReinforceManager$", pin = 0x1453FE920, method = "app.ReinforceManager.purchase" }

local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_PERIOD   = 1.0        -- s between key-file reads (same as printer_gate)
local KEYS_MAX_READ = 1048576    -- bytes; larger = invalid
local KEYS_MAX_AGE  = 300        -- s; written_at missing/older = runner gone = do not block

local COUNTERS = { "calls", "blocked", "passed_own_delivery", "passed_other_perk", "passed_other_action",
                   "passed_unreadable", "passed_not_gated" }
local PERK_COUNTERS = { "calls", "blocked", "passed_own_delivery", "passed_other_action", "passed_not_gated" }
local PERK_ORDER = { "perk_id", "gate", "calls", "blocked", "passed_own_delivery", "passed_other_action",
                     "passed_not_gated", "blocked_first_t", "blocked_last_t" }
local EVENT_ORDER = { "seq", "t", "last_t", "n", "kind", "decision", "perk_id", "action", "free", "own_marker",
                      "reason" }
local BLOCK_ORDER = { "schema", "enabled", "gate_open", "gate_ids", "gate_reason", "state", "blocker", "boot_id",
                      "hook", "unresolved", "code_pointer", "counters", "perks", "blocked_first_t",
                      "blocked_last_t", "last_error", "next_seq", "events" }
-- State (plain data only)
-- ---------------------------------------------------------------------------
local S = { enabled = false, state = "off", blocker = nil, attempted = false, sdk = nil, call_original = nil,
            skip_original = nil, hook = "off", unresolved = {}, code_pointer = nil, last_error = nil,
            first_t = nil, last_t = nil }
local C = {}
for _, n in ipairs(COUNTERS) do C[n] = 0 end
local P = {}                                            -- perk name -> per-perk counters + blocked first/last t
for _, name in ipairs(PERK_NAMES) do
    P[name] = {}
    for _, n in ipairs(PERK_COUNTERS) do P[name][n] = 0 end
end
local _ring, _count, _seq = {}, 0, 0
local _last, _last_n = {}, 0                            -- decision key -> { ev, t }
-- Gate: the runner's key file says which story grants are to be blocked.
local _gate, _gate_error = false, "not_loaded"          -- _gate = true only while a fresh valid key file names an id
local _gate_ids = {}                                    -- watched perk id -> true (the fresh key file's gate set)
local _keys_t = nil
local _gate_t = nil                                     -- os.clock of the last completed key-file read
local GATE_TTL = 5.0                                    -- s; older = the frame poll stopped -> not blocked
local ENV = {}                                          -- test seams: open, json_load, time

local util = require("pragmata_ap.util")
local clock = util.clock

local function ms(t) return math.floor(t * 1000) end

local function int(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) or v == math.huge or v == -math.huge then return nil end
    if math.tointeger ~= nil then return math.tointeger(v) or v end
    return v
end

-- hook arg (void*) -> low 32 bits as a plain number, or nil
local function prim(ptr)
    local ok, v = pcall(S.sdk.to_int64, ptr)
    if not ok then return nil end
    v = int(v)
    if v == nil then return nil end
    return v % TWO32
end

local function emit(e)
    e.seq, e.__order = _seq, EVENT_ORDER
    _seq = _seq + 1
    if _count < RING_CAP then
        _count = _count + 1
        _ring[_count] = e
    else
        for i = 2, _count do _ring[i - 1] = _ring[i] end
        _ring[_count] = e
    end
end

local function short(where, err)
    local ok, m = pcall(function()
        return string.sub((string.gsub(tostring(where) .. ": " .. tostring(err), "[%c\127]", " ")), 1, MAX_ERR)
    end)
    return ok and m or tostring(where)
end

local function fault(where, err)
    S.state, S.blocker = "faulted", where
    S.last_error = short(where, err)
    pcall(emit, { t = ms(clock()), kind = "fault", reason = where })
end

local function own_delivery()
    local ok, v = pcall(rawget, _G, AP_GRANT_FLAG_KEY)
    return ok and v ~= nil
end

-- Count one decision (pc = the watched perk's counters, nil otherwise); a new event unless the same key was logged
-- less than EVENT_GAP s ago.
local function note(decision, id, action, free, own, now, pc)
    C[decision] = C[decision] + 1
    if pc ~= nil then pc[decision] = pc[decision] + 1 end
    local key = decision .. ":" .. tostring(id) .. ":" .. tostring(action)
    local last = _last[key]
    if last ~= nil and now >= last.t and now - last.t < EVENT_GAP then
        last.ev.n = last.ev.n + 1
        last.ev.last_t = ms(now)
        return
    end
    local e = { t = ms(now), last_t = ms(now), n = 1, kind = "decision", decision = decision, perk_id = id,
                action = action, free = free, own_marker = own }
    emit(e)
    if last == nil then
        if _last_n >= KEY_CAP then _last, _last_n = {}, 0 end
        _last_n = _last_n + 1
    end
    _last[key] = { ev = e, t = now }
end

-- ReinforceManager.purchase(uint id, uint action, bool free): args[3..5] (low 32 bits / low byte). -> true = skip.
-- The story sets a chapter flag per ability (the "Ability Acquired" checks, which still fire); onUpdate then
-- calls updatePurchaseCondition(id), which calls purchase(id, 0x51A97B3C, false) for the free Unlock action.
-- A watched id with action Unlock and free == false in the fresh gate set is skipped ("blocked") unless the
-- own-delivery marker is set. Other decisions are logged as passed_other_perk, passed_other_action,
-- passed_not_gated or passed_unreadable. The block lasts for the boot: the next load re-runs
-- updatePurchaseCondition and grants the ability when the gate is off.
local function pre_body(args)
    local now = clock()
    C.calls = C.calls + 1
    local id, action, fv = prim(args[3]), prim(args[4]), prim(args[5])
    local free = nil
    if fv ~= nil then free = (fv % 256) ~= 0 end
    if id == nil or action == nil then note("passed_unreadable", id, action, free, nil, now); return false end
    local name = STORY[id]
    if name == nil then
        note("passed_other_perk", id, action, free, nil, now); return false
    end
    local pc = P[name]
    pc.calls = pc.calls + 1
    local own = own_delivery()
    if own then note("passed_own_delivery", id, action, free, true, now, pc); return false end
    if action ~= ACTION_UNLOCK then note("passed_other_action", id, action, free, false, now, pc); return false end
    -- production: only while the runner says pooled and not owned for this id (stale / missing /
    -- invalid -> no block); exact story call only (free == false); the gate must name the id
    -- and be freshly polled (<= GATE_TTL s: fail open)
    if (free ~= false or _gate_ids[id] ~= true or _gate_t == nil or now < _gate_t
                    or now - _gate_t > GATE_TTL) then
        note("passed_not_gated", id, action, free, false, now, pc); return false
    end
    note("blocked", id, action, free, false, now, pc)
    if S.first_t == nil then S.first_t = now end
    S.last_t = now
    if pc.first_t == nil then pc.first_t = now end
    pc.last_t = now
    return true
end

local function pre(args)
    if S.state ~= "armed" then return S.call_original end
    local ok, v = pcall(pre_body, args)
    if not ok then fault("pre_error", v); return S.call_original end
    if v == true then return S.skip_original end
    return S.call_original
end

local function post(retval) return retval end

-- ---------------------------------------------------------------------------
-- Configuration / install (one-shot, never retried; from the entry's world-loaded poll)
-- ---------------------------------------------------------------------------
-- opts = { enabled } (strict boolean). Blocks only per the runner key file.
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    if not S.enabled then S.state, S.blocker = "off", nil
    elseif not S.attempted then S.state, S.blocker = "unverified", "pending_install" end
    return S.enabled
end

-- Key file (runner-written, schema pragmata.suppress_keys/1): vanilla_rewards == "suppress" AND written_at fresh;
-- gate set = story_ability_block_ids (runner: watched perks pooled and not owned; unwatched ids ignored) UNION
-- { Overdrive } if overdrive_story_block == true (older runner key). -> set (id -> true; may be empty), reason|nil.
-- Called from the entry's frame poll (<= 1 read / KEYS_PERIOD), never inside a hook.
function M.parse_gate(doc)
    local ids = {}
    if type(doc) ~= "table" then return ids, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return ids, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return ids, "vanilla_rewards_not_suppress" end
    local list = doc.story_ability_block_ids
    if type(list) == "table" then
        for i = 1, MAX_GATE_IDS do
            local v = list[i]
            if v == nil then break end
            v = int(v)
            if v ~= nil and STORY[v] ~= nil then ids[v] = true end
        end
    end
    if doc.overdrive_story_block == true then ids[OVERDRIVE] = true end
    if next(ids) == nil then return ids, "not_requested" end
    return ids, nil
end

local function load_gate()
    local open = ENV.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then return {}, "missing" end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then return {}, "unreadable" end
    if #data > KEYS_MAX_READ then return {}, "too_large" end
    local loader = ENV.json_load
    if loader == nil and type(json) == "table" then loader = json.load_file end
    if type(loader) ~= "function" then return {}, "json_unavailable" end
    local jok, doc = pcall(loader, KEYS_PATH)
    if not jok then return {}, "invalid_json" end
    local g, why = M.parse_gate(doc)
    local wa = type(doc) == "table" and doc.written_at or nil
    if type(wa) ~= "number" or wa ~= wa then return {}, "written_at_missing" end
    local tok, nowt = pcall(ENV.time or os.time)
    -- also a file stamped > 60 s in the FUTURE (clock skew / leftover) is not fresh: fail-open, never block
    if not tok or type(nowt) ~= "number" or nowt - wa > KEYS_MAX_AGE or wa - nowt > 60 then
        return {}, "written_at_stale"
    end
    return g, why
end

-- gate set -> names in STORY_PERKS order ("block:overdrive,cleanse") / ids list
local function gate_names(g)
    local out = {}
    for _, p in ipairs(STORY_PERKS) do if g[p.id] == true then out[#out + 1] = p.name end end
    return table.concat(out, ",")
end

function M.poll()
    if not S.enabled then return end
    local now = clock()
    if _keys_t ~= nil and now >= _keys_t and now - _keys_t < KEYS_PERIOD then return end
    _keys_t = now
    local ok, g, why = pcall(load_gate)
    if not ok or type(g) ~= "table" then g, why = {}, "load_error" end
    _gate_ids, _gate_error, _gate_t = g, why, now
    _gate = next(g) ~= nil
    local tag = _gate and ("block:" .. gate_names(g)) or tostring(why)
    if tag ~= S.last_gate_tag then                      -- key-file state change -> one event
        S.last_gate_tag = tag
        emit({ t = ms(now), kind = "gate", reason = tag })
    end
end

function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

local full_name = util.full_name

-- -> method definition, or nil + reason. Exact signature only; every check must pass.
local function resolve(sdk_)
    local tok, td = pcall(sdk_.find_type_definition, SPEC.type)
    if not tok or td == nil then return nil, "type_unresolved" end
    local mok, md = pcall(function() return td:get_method(SPEC.sig) end)
    if not mok or md == nil then return nil, "unresolved" end
    local ok, why = pcall(function()
        if md:is_static() ~= false then return "static" end
        if md:get_num_params() ~= #SPEC.params then return "arity" end
        local pts = md:get_param_types()
        for i, want in ipairs(SPEC.params) do
            local n = full_name(pts and pts[i])
            if n == nil or string.find(n, want) == nil then return "param" .. i end
        end
        local rn = full_name(md:get_return_type())
        if rn == nil or string.find(rn, SPEC.ret) == nil then return "return_type" end
        local dn = full_name(md:get_declaring_type())
        if dn == nil or string.find(dn, SPEC.declaring) == nil then return "declaring_type" end
        local a = int(sdk_.to_int64(md:get_function()))
        S.code_pointer = a
        if a == nil then return "code_pointer_unreadable" end
        if a == 0 then return "code_pointer_zero" end
        if a ~= SPEC.pin then return "code_pointer" end
        return nil
    end)
    if not ok then return nil, "verify_error" end
    if why ~= nil then return nil, why end
    return md, nil
end

-- deps = { sdk }.
function M.try_install(deps)
    if not S.enabled or S.attempted then return M.status() end
    S.attempted = true
    local function no(why, what)
        S.state, S.blocker, S.hook = "unverified", why, "unverified"
        if what ~= nil then S.unresolved[#S.unresolved + 1] = what end
        emit({ t = ms(clock()), kind = "install", reason = why })
    end
    local ok, err = pcall(function()
        local sdk_ = type(deps) == "table" and deps.sdk or nil
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_int64) ~= "function"
                or type(sdk_.find_type_definition) ~= "function" or type(sdk_.PreHookResult) ~= "table"
                or sdk_.PreHookResult.CALL_ORIGINAL == nil or sdk_.PreHookResult.SKIP_ORIGINAL == nil then
            return no("sdk_unavailable")
        end
        S.sdk = sdk_
        S.call_original, S.skip_original = sdk_.PreHookResult.CALL_ORIGINAL, sdk_.PreHookResult.SKIP_ORIGINAL
        local md, why = resolve(sdk_)
        if md == nil then return no("purchase_" .. tostring(why), SPEC.method) end
        if not pcall(sdk_.hook, md, pre, post) then return no("hook_failed", SPEC.method) end
        S.hook, S.state, S.blocker = "armed", "armed", nil
        emit({ t = ms(clock()), kind = "install", reason = "armed" })
    end)
    if not ok then
        S.state, S.blocker, S.hook = "unverified", "install_error", "unverified"
        S.last_error = short("install", err)
    end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block(boot_id)
    if not S.enabled then return nil end
    local events = {}
    for i = 1, _count do events[i] = _ring[i] end
    local counters = { __order = COUNTERS }
    for _, n in ipairs(COUNTERS) do counters[n] = C[n] end
    local unresolved = {}
    for i, v in ipairs(S.unresolved) do unresolved[i] = v end
    local gate_ids, perks = {}, { __order = PERK_NAMES }
    for _, p in ipairs(STORY_PERKS) do
        if _gate_ids[p.id] == true then gate_ids[#gate_ids + 1] = p.id end
        local pc = P[p.name]
        local o = { __order = PERK_ORDER, perk_id = p.id, gate = _gate_ids[p.id] == true,
                    blocked_first_t = pc.first_t ~= nil and ms(pc.first_t) or nil,
                    blocked_last_t = pc.last_t ~= nil and ms(pc.last_t) or nil }
        for _, n in ipairs(PERK_COUNTERS) do o[n] = pc[n] end
        perks[p.name] = o
    end
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, gate_open = _gate,
             gate_ids = gate_ids, gate_reason = _gate_error, state = S.state, blocker = S.blocker,
             boot_id = type(boot_id) == "string" and boot_id or nil, hook = S.hook, unresolved = unresolved,
             code_pointer = S.code_pointer, counters = counters, perks = perks,
             blocked_first_t = S.first_t ~= nil and ms(S.first_t) or nil,
             blocked_last_t = S.last_t ~= nil and ms(S.last_t) or nil,
             last_error = S.last_error, next_seq = _seq, events = events }
end

function M.status()
    return { enabled = S.enabled, state = S.state, blocker = S.blocker, attempted = S.attempted,
             last_error = S.last_error }
end

M._internals = {
    ENV = ENV, gate = function() return _gate, _gate_error, _gate_ids end,
    SCHEMA = SCHEMA, OVERDRIVE = OVERDRIVE, ACTION_UNLOCK = ACTION_UNLOCK, SPEC = SPEC, EVENT_GAP = EVENT_GAP,
    AP_GRANT_FLAG_KEY = AP_GRANT_FLAG_KEY, STORY_PERKS = STORY_PERKS,
}

return M
