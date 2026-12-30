-- pragmata_ap.filament_assist: off-by-default Sector 5 exit assist (entry flag FILAMENT_ASSIST_ENABLED).
-- After the Experimental Pragmatics boss the way back is blocked by 4 dead-filament barriers (sm75_139_10)
-- that only Cleanse erases. overdrive_block withholds Cleanse until the AP item is received, so this module
-- erases exactly those 4 barriers natively, only while Cleanse is withheld and not yet owned.
-- Writes _IsOn = true (and _IsDirty) on the BooleanSwitchData of an allowlisted sm75_037_10PropDriver from a
-- PRE hook on its onUpdate, with read-back; the driver's own update then performs the erase. Reads the
-- chapter_state snapshot and the runner's suppress_keys.json. Output: observer.json block filament_assist
-- (schema pragmata.filament_assist/1).
-- Safety: touches no other prop, chapter flag, perk, inventory, save or StateManager entry. While not armed
-- the hook costs one boolean test; it is armed only from the entry poll (once per second), never in the hook.
-- Loading performs no SDK call.

local M = {}

local SCHEMA        = "pragmata.filament_assist/1"
local DRIVER        = "app.sm75_037_10PropDriver"
local BSD           = "app.structure.BooleanSwitchData"
local STRUCT        = "app.StructureData"
local RM            = "app.ReinforceManager"
local CORE_TYPE     = "app.PropCore"
local DRIVER_FN     = 0x144EF0D60            -- onUpdate of the driver (build pin)
local SW_OFFSET, ON_OFFSET, DIRTY_OFFSET = 224, 32, 24
local CLEANSE       = 4251594225
local CHAPTER_HASH  = 236456735              -- murmur3 utf-16le "chp_s050"
local FLAG_GRANT, FLAG_ESCAPE = 6, 4         -- chp_s050 flag indexes (0-based); grant = Cleanse, escape = done
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_MAX_READ = 1048576
local KEYS_MAX_AGE  = 300
local KEYS_CAP      = 64
local EVAL_PERIOD   = 1.0                    -- s between arming evaluations
local NEG_TTL       = 1.0                    -- s a non-target / erased driver address is skipped
local NEG_CAP       = 256
local RING_CAP      = 64
local MAX_ERR       = 120
local HOOK_ERROR_MAX = 3         -- hook Lua errors tolerated per boot; the 3rd turns the assist off
                                 -- for the rest of the boot
local GUID_PATTERN  = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local ZERO_GUID     = "00000000-0000-0000-0000-000000000000"
-- the 4 allowlisted red barriers of st50_700
local ALLOW = { ["c991cfe1-0a7d-4e33-9079-b8be195d5b75"] = "A", ["6bebcf69-1ed3-457c-8edf-af805095389f"] = "B",
                ["f6f97190-a1ac-09b4-11d5-1714d7612c1b"] = "C", ["78f3df97-6b63-4ade-a572-3655e26effb1"] = "D" }

local TOTALS = { "evals", "armed_evals", "hook_calls_armed", "writes", "write_failed", "skipped_erased",
                 "skipped_other", "dirty_failed", "hook_errors" }
local EVENT_ORDER = { "seq", "t", "kind", "action", "reason", "barrier", "spawn_id", "read_back", "dirty" }
local BLOCK_ORDER = { "schema", "enabled", "state", "blocker", "boot_id",
                      "armed", "arm_reason", "faulted", "code_pointer", "hook", "keys_error",
                      "totals", "written", "last_error", "next_seq", "truncated", "events" }

local S = { enabled = false, state = "off", blocker = nil,
            attempted = false, sdk = nil, call_original = nil, own_md = nil, comp_md = nil, go_md = nil,
            core_type = nil,
            code_pointer = nil, armed = false, arm_reason = "not_evaluated",
            faulted = false, eval_t = nil, keys_error = "not_loaded", totals = {}, written = {}, neg = {}, neg_n = 0,
            seq = 0, truncated = false, ring = {}, last_error = nil, env = {} }
for _, k in ipairs(TOTALS) do S.totals[k] = 0 end

local util = require("pragmata_ap.util")
local clock = util.clock
local function ms(t) return math.floor(t * 1000) end
local function short(where, e)
    local ok, s = pcall(function()
        return string.sub((string.gsub(tostring(where) .. ": " .. tostring(e), "[%c\127]", " ")), 1, MAX_ERR)
    end)
    return ok and s or tostring(where)
end
local full_name = util.full_name
local function runtime_type(obj)
    if obj == nil then return nil end
    local ok, td = pcall(function() return obj:get_type_definition() end)
    return ok and full_name(td) or nil
end
local field = util.field
local function emit(e)
    e.seq, e.__order = S.seq, EVENT_ORDER
    S.seq = S.seq + 1
    S.ring[#S.ring + 1] = e
    if #S.ring > RING_CAP then table.remove(S.ring, 1); S.truncated = true end
end

-- opts = { enabled } (strict boolean)
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    if not S.enabled then S.state, S.blocker = "off", nil
    elseif not S.attempted then S.state, S.blocker = "pending", "pending_install" end
    return S.enabled
end
function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

-- ---------------------------------------------------------------------------
-- Arming inputs (entry frame poll only; each read under pcall by the caller)
-- ---------------------------------------------------------------------------
-- chapter_state snapshot block -> grant (bool), escape (bool), or nil + reason when unknown.
function M.read_flags(cs)
    if type(cs) ~= "table" or cs.known ~= true or type(cs.contexts) ~= "table" then return nil, "chapter_unknown" end
    for _, c in ipairs(cs.contexts) do
        if type(c) == "table" and c.chapter_hash == CHAPTER_HASH then
            local f = c.flags
            if type(f) ~= "string" or #f <= FLAG_GRANT then return nil, "flags_unreadable" end
            local g, e = string.sub(f, FLAG_GRANT + 1, FLAG_GRANT + 1), string.sub(f, FLAG_ESCAPE + 1, FLAG_ESCAPE + 1)
            if (g ~= "0" and g ~= "1") or (e ~= "0" and e ~= "1") then return nil, "flags_unreadable" end
            return g == "1", e == "1"
        end
    end
    return nil, "chapter_absent"
end

-- doc -> true when the runner key file lists Cleanse in story_ability_block_ids; false when not; nil + reason.
function M.parse_withheld(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local l = doc.story_ability_block_ids
    if type(l) ~= "table" then return false end
    for i = 1, KEYS_CAP do
        local v = l[i]
        if v == nil then break end
        if v == CLEANSE then return true end
    end
    return false
end

local function keys_withheld()
    local open = S.env.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then return nil, "missing" end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then return nil, "unreadable" end
    if #data > KEYS_MAX_READ then return nil, "too_large" end
    local loader = S.env.json_load
    if loader == nil and type(json) == "table" then loader = json.load_file end
    if type(loader) ~= "function" then return nil, "json_unavailable" end
    local jok, doc = pcall(loader, KEYS_PATH)
    if not jok then return nil, "invalid_json" end
    local w, why = M.parse_withheld(doc)
    if w == nil then return nil, why end
    local wa = doc.written_at
    if type(wa) ~= "number" or wa ~= wa then return nil, "written_at_missing" end
    local tok, nowt = pcall(S.env.time or os.time)
    if not tok or type(nowt) ~= "number" or nowt - wa > KEYS_MAX_AGE or wa - nowt > 60 then
        return nil, "written_at_stale"
    end
    return w
end

-- overdrive_block counted a block of Cleanse this boot (its block() table; plain reads).
local function blocked_by_overdrive()
    local ob = package.loaded["pragmata_ap.overdrive_block"]
    if type(ob) ~= "table" or type(ob.block) ~= "function" then return false end
    local ok, b = pcall(ob.block, nil)
    if not ok or type(b) ~= "table" or type(b.perks) ~= "table" then return false end
    local c = b.perks.cleanse
    return type(c) == "table" and type(c.blocked) == "number" and c.blocked > 0
end

local function cleanse_owned()
    local ok, v = pcall(function()
        local mgr = S.sdk.get_managed_singleton(RM)
        if mgr == nil or full_name(mgr:get_type_definition()) ~= RM then return nil end
        return S.own_md:call(mgr, CLEANSE)
    end)
    if ok and (v == true or v == false) then return v end
    return nil
end

-- -> true | false, reason   (the two ownership conditions)
local function ownership_ok()
    local owned = cleanse_owned()
    if owned == nil then return false, "cleanse_ownership_unknown" end
    if owned then return false, "cleanse_owned" end
    local w, why = keys_withheld()
    S.keys_error = why
    if w ~= true and not blocked_by_overdrive() then
        return false, w == false and "cleanse_not_withheld" or ("withheld_unknown:" .. tostring(why))
    end
    return true
end

local function set_arm(on, reason, now)
    if on ~= S.armed or reason ~= S.arm_reason then
        emit({ t = ms(now), kind = on and "armed" or "disarmed", reason = reason, action = on and "prod" or "" })
    end
    if on and not S.armed then
        S.neg, S.neg_n, S.written = {}, 0, {}               -- a new episode starts clean
    end
    S.armed, S.arm_reason = on, reason
end

-- Entry frame poll. snap = this poll's snapshot (chapter_state required). At most one
-- evaluation per EVAL_PERIOD.
function M.poll(snap)
    if not S.enabled or S.state ~= "armed" then return S.state end
    local ok, e = pcall(function()
        local now = clock()
        if S.eval_t ~= nil and now >= S.eval_t and now - S.eval_t < EVAL_PERIOD then return end
        S.eval_t = now
        S.totals.evals = S.totals.evals + 1
        if S.faulted then                                       -- a hook-error fault keeps its reason
            set_arm(false, S.arm_reason == "hook_error" and "hook_error" or "write_failed_this_boot", now)
            return
        end
        local grant, escape = M.read_flags(type(snap) == "table" and snap.chapter_state or nil)
        local chapter_ok, why = false, nil
        if grant == nil then why = escape
        elseif not grant then why = "grant_not_reached"
        elseif escape then why = "escape_done"
        else chapter_ok = true end
        if not chapter_ok then set_arm(false, why, now); return end
        local own, owhy = ownership_ok()
        if not own then set_arm(false, owhy, now); return end
        S.totals.armed_evals = S.totals.armed_evals + 1
        set_arm(true, "armed", now)
    end)
    if not ok then
        S.last_error = short("poll", e)
        S.armed = false   -- an error never leaves the hook armed
    end
    return S.state
end

-- ---------------------------------------------------------------------------
-- Hook (PRE on the driver's onUpdate). Unarmed fast path = one boolean test.
-- ---------------------------------------------------------------------------
local function spawn_id(this)
    local go = S.go_md:call(this)
    if go == nil then return nil end
    local comp = S.comp_md:call(go, S.core_type)
    if comp == nil or runtime_type(comp) ~= CORE_TYPE then return nil end
    local reflect = require("pragmata_ap.reflect")
    local s = reflect.guid_string(field(field(comp, "_ContextID"), "_RawID"))
    if type(s) ~= "string" or s == ZERO_GUID or string.find(s, GUID_PATTERN) == nil then return nil end
    return string.lower(s)
end

local function negative(addr, now)
    if S.neg_n >= NEG_CAP then S.neg, S.neg_n = {}, 0 end
    if S.neg[addr] == nil then S.neg_n = S.neg_n + 1 end
    S.neg[addr] = now
end

-- Armed only when chp_s050 flag 6 == 1 (Cleanse grant point passed), flag 4 == 0 (escape not finished), the
-- Cleanse perk 4251594225 reads exactly not unlocked, and Cleanse is withheld (story_ability_block_ids lists it,
-- or overdrive_block counted a block this boot). Unknown means not armed. While armed, each call does one
-- address read, a 1 s per-address negative cache, then the driver's _IsOn read; the spawn id is read only for
-- drivers not yet erased and not cached.
-- Field layout: driver _SwitchDataHandle @224, BooleanSwitchData _IsOn @32, StructureData _IsDirty @24.
local function on_driver(args)
    S.totals.hook_calls_armed = S.totals.hook_calls_armed + 1
    local now = clock()
    local aok, addr = pcall(S.sdk.to_int64, args[2])
    if not aok or type(addr) ~= "number" then addr = nil end
    local t0 = addr ~= nil and S.neg[addr] or nil
    if t0 ~= nil and now >= t0 and now - t0 < NEG_TTL then return end
    local this = S.sdk.to_managed_object(args[2])
    if runtime_type(this) ~= DRIVER then if addr then negative(addr, now) end; return end
    local sw = field(this, "_SwitchDataHandle")
    local on = field(sw, "_IsOn")
    if on ~= false then                                         -- already erased / unreadable: untouched
        if on == true then S.totals.skipped_erased = S.totals.skipped_erased + 1 end
        if addr then negative(addr, now) end
        return
    end
    local sid = spawn_id(this)
    local barrier = nil
    if sid ~= nil then
        barrier = ALLOW[sid]
    end
    if barrier == nil then
        S.totals.skipped_other = S.totals.skipped_other + 1
        if addr then negative(addr, now) end
        return
    end
    sw:set_field("_IsOn", true)
    local back = field(sw, "_IsOn")
    if back ~= true then
        S.totals.write_failed = S.totals.write_failed + 1
        S.faulted = true
        S.armed, S.arm_reason = false, "write_failed_this_boot"
        emit({ t = ms(now), kind = "barrier", action = "write_failed", barrier = barrier, spawn_id = sid,
               read_back = back })
        return
    end
    local dok = pcall(function() sw:set_field("_IsDirty", true) end)
    local dirty = dok and field(sw, "_IsDirty") or nil
    if dirty ~= true then S.totals.dirty_failed = S.totals.dirty_failed + 1 end
    S.totals.writes = S.totals.writes + 1
    S.written[sid] = "written"
    if addr then negative(addr, now) end
    emit({ t = ms(now), kind = "barrier", action = "written", barrier = barrier, spawn_id = sid, read_back = back,
           dirty = dirty })
end

local function pre(args)
    if S.armed then                                              -- the only work while unarmed: this test
        local ok, e = pcall(on_driver, args)
        if not ok then
            S.totals.hook_errors = S.totals.hook_errors + 1
            S.last_error = short("hook", e)
            pcall(emit, { t = ms(clock()), kind = "hook", action = "error", reason = S.last_error })
            if S.totals.hook_errors >= HOOK_ERROR_MAX then              -- persistent: off for the boot
                S.armed, S.arm_reason, S.faulted = false, "hook_error", true
            end
        end
    end
    return S.call_original
end

-- ---------------------------------------------------------------------------
-- Install (one-shot metadata verification + hook; never retried)
-- ---------------------------------------------------------------------------
local function fail(code) error({ code = code }, 0) end

local function verify_field(td, name, want_type, offset, decl)
    local f = td:get_field(name)
    if f == nil or f:get_name() ~= name or full_name(f:get_declaring_type()) ~= decl
            or full_name(f:get_type()) ~= want_type or f:is_static() ~= false or f:is_literal() ~= false
            or f:get_offset_from_base() ~= offset then
        fail("field_" .. name)
    end
end

local function getter(sdk_, tname, sig, nparams, ptype)
    local td = sdk_.find_type_definition(tname)
    local md = td ~= nil and td:get_method(sig) or nil
    if md == nil or md:is_static() ~= false or md:get_num_params() ~= nparams then return nil end
    if ptype ~= nil then
        local pts = md:get_param_types()
        if full_name(pts and pts[1]) ~= ptype then return nil end
    end
    return md
end

function M.try_install(deps)
    if not S.enabled or S.attempted then return S.state end
    S.attempted = true
    local sdk_ = type(deps) == "table" and deps.sdk or nil
    if type(sdk_) ~= "table" or type(sdk_.find_type_definition) ~= "function" or type(sdk_.hook) ~= "function"
            or type(sdk_.to_int64) ~= "function" or type(sdk_.to_managed_object) ~= "function"
            or type(sdk_.get_managed_singleton) ~= "function" or type(sdk_.typeof) ~= "function" then
        S.state, S.blocker = "failed", "sdk_unavailable"
        return S.state
    end
    local ok, e = pcall(function()
        local dtd = sdk_.find_type_definition(DRIVER)
        if full_name(dtd) ~= DRIVER then fail("driver_type") end
        verify_field(dtd, "_SwitchDataHandle", BSD, SW_OFFSET, DRIVER)
        local btd = sdk_.find_type_definition(BSD)
        if full_name(btd) ~= BSD or btd:is_value_type() ~= false then fail("bsd_type") end
        verify_field(btd, "_IsOn", "System.Boolean", ON_OFFSET, BSD)
        local std = sdk_.find_type_definition(STRUCT)
        if full_name(std) ~= STRUCT then fail("structure_type") end
        verify_field(std, "_IsDirty", "System.Boolean", DIRTY_OFFSET, STRUCT)
        local rtd = sdk_.find_type_definition(RM)
        local omd = rtd ~= nil and rtd:get_method("isUnlock(System.UInt32)") or nil
        if omd == nil or omd:is_static() ~= false or omd:get_num_params() ~= 1
                or full_name(omd:get_return_type()) ~= "System.Boolean"
                or full_name(omd:get_declaring_type()) ~= RM then
            fail("is_unlock")
        end
        local go = getter(sdk_, "app.DriverBase", "get_GameObject()", 0, nil)
        local comp = getter(sdk_, "via.GameObject", "getComponent(System.Type)", 1, "System.Type")
        if go == nil or comp == nil then fail("getters") end
        if not dtd:is_a("app.DriverBase") then fail("driver_base") end
        local ct = sdk_.typeof(CORE_TYPE)
        if ct == nil then fail("core_type") end
        local md = dtd:get_method("onUpdate()")
        if md == nil or md:get_name() ~= "onUpdate" or md:is_static() ~= false or md:get_num_params() ~= 0
                or full_name(md:get_declaring_type()) ~= DRIVER then
            fail("on_update")
        end
        local p = sdk_.to_int64(md:get_function())
        if type(p) ~= "number" or p == 0 then fail("fn_nil") end
        S.code_pointer = p
        if p ~= DRIVER_FN then fail("fn_pin_mismatch") end
        S.sdk, S.own_md, S.go_md, S.comp_md, S.core_type = sdk_, omd, go, comp, ct
        S.call_original = sdk_.PreHookResult and sdk_.PreHookResult.CALL_ORIGINAL
        if not pcall(sdk_.hook, md, pre, function(r) return r end) then fail("hook_failed") end
    end)
    if ok then
        -- "armed" = installed and polling; S.armed = the erase window is open
        S.state, S.blocker = "armed", nil
    else
        S.state = "failed"
        if type(e) == "table" and type(e.code) == "string" then S.blocker = e.code
        else S.blocker, S.last_error = "verify_error", short("install", e) end
    end
    return S.state
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block(boot_id)
    if not S.enabled then return nil end
    local events, written = {}, {}
    for i, ev in ipairs(S.ring) do events[i] = ev end
    for sid, v in pairs(S.written) do written[#written + 1] = { spawn_id = sid, barrier = ALLOW[sid], state = v } end
    table.sort(written, function(a, b) return a.spawn_id < b.spawn_id end)
    local totals = { __order = TOTALS }
    for _, k in ipairs(TOTALS) do totals[k] = S.totals[k] end
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, state = S.state, blocker = S.blocker,
             boot_id = type(boot_id) == "string" and boot_id or nil, armed = S.armed, arm_reason = S.arm_reason,
             faulted = S.faulted, code_pointer = S.code_pointer,
             hook = DRIVER .. ".onUpdate", keys_error = S.keys_error, totals = totals, written = written,
             last_error = S.last_error, next_seq = S.seq, truncated = S.truncated, events = events }
end

M._internals = {
    SCHEMA = SCHEMA, ALLOW = ALLOW, CLEANSE = CLEANSE, CHAPTER_HASH = CHAPTER_HASH, DRIVER_FN = DRIVER_FN,
    pre = pre, armed = function() return S.armed end,
    env = function(e) S.env = type(e) == "table" and e or {} end,
    eval_reset = function() S.eval_t = nil end,
}

return M
