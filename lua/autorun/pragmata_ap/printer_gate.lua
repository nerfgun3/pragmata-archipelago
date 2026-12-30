-- pragmata_ap.printer_gate: hides Unit Printer entries for abilities, hacking nodes and weapons that are AP items in
-- this slot, so the printer cannot sell what the randomizer delivers. Off by default.
-- Hooks app.ReinforceManager.getCurrentHideType (POST: a non-Hide answer for a pooled, not-owned base entry becomes
-- Hide), plus a second hook on app.sm72_037_10PropDriver.lotteryPick for the in-level weapon selection box.
-- Reads the runner's suppress_keys.json (pool_perk_ids, blocked_print_weapon_ids) from the poll, never inside a hook.
-- Writes observer.json block printer_gate (schema pragmata.printer_gate/1).
-- Safety: unresolved types, signatures or code pointers mean no hook ("unverified"); a Lua error in a hook faults the
-- module and the hooks stay pass-through; a missing or stale key file blocks nothing. No managed object is kept.

local M = {}

local SCHEMA        = "pragmata.printer_gate/1"
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
-- Field printer part only (log_only | armed): it replaces a choice only when "armed".
-- Ships armed; a stage script may flip it back.
local FIELD_PRINTER_MODE = "armed"
-- Shelter weapon tab part (see header): "armed" | "log_only" | "off".
local SHELTER_WEAPON_MODE = "armed"
local KEYS_PERIOD   = 1.0        -- s between key-file reads (same as reward_gate)
local KEYS_MAX_READ = 1048576    -- bytes; larger = invalid (same as reward_gate)
local KEYS_MAX_AGE  = 300        -- s; written_at missing/older = runner gone = nothing blocked (same as reward_gate)
local KEYS_CAP      = 256        -- pool_perk_ids entries read
local OWN_TTL       = 0.25       -- s an isUnlock answer is reused (the grid asks every perk per rebuild)
local RING_CAP      = 64
local MAX_ERR       = 120
local TWO32         = 4294967296
local RM            = "app.ReinforceManager"
local HIDE_SIG      = "getCurrentHideType(System.UInt32, System.UInt32, System.Int32)"
local HIDE_PARAMS   = { "System.UInt32", "System.UInt32", "System.Int32" }
local HIDE_RET      = "app.ReinforceHideType"
local OWN_SIG       = "isUnlock(System.UInt32)"
-- Each pin is the code pointer of its method on the supported game build.
local PIN_GET_HIDE  = 0x1406B7130   -- getCurrentHideType (callers: ui5100.setupGrid, tab NEW badge, ...)
local ACTION_UNLOCK = 0x51A97B3C    -- base Unlock action hash (setupGrid, isPurchase, checkHideType branch)
local HIDE          = 0             -- app.ReinforceHideType.Hide

-- The 15 printer base entries that may be blocked: abilities Critical Shot, Auto-hacking, Fast
-- Moves, EC Thrusters, Object Scan, Bot Scan, Offense / Combust / Strike / Hybrid / Boost
-- Mode; node prints Decode, Multihack, Confuse, Heat. Anything else is never blocked.
local BASE_IDS = { 1379549660, 4133191251, 690202999, 2253119052, 2544407042, 2960685315, 3345336964, 1189307844,
                   3735227779, 3575509088, 1147259676, 1585667794, 3889127890, 4085891812, 1317660761 }
-- Story abilities, never blocked (same as STORY_PERK_IDS in reward_gate.lua): Lim Eraser,
-- Cleanse, Deletion Protocol, Overdrive, story Scan.
local STORY_PERK_IDS = { 3553535700, 4251594225, 3372994762, 1908363473, 2481915581 }
local BASE, STORY = {}, {}
for _, v in ipairs(BASE_IDS) do BASE[v] = true end
for _, v in ipairs(STORY_PERK_IDS) do STORY[v] = true end

local COUNTERS = { "calls", "base_calls", "blocked", "already_hidden", "vanilla_owned", "owned_unknown",
                   "vanilla_no_keys", "vanilla_not_in_pool", "retval_unreadable", "no_storage" }
local EVENT_ORDER = { "seq", "t", "kind", "perk_id", "weapon_id", "slot", "replacement", "source", "decision",
                      "vanilla",
                      "log_only", "reason", "n" }
local BLOCK_ORDER = { "schema", "enabled", "state", "blocker", "boot_id", "hook", "unresolved",
                      "code_pointer", "keys_error", "keys_loaded", "keys_refused", "candidates", "counters",
                      "last_error", "field_hook", "weapon_tab", "next_seq", "events" }
-- Shelter weapon tab part (rides on the perk hook): own state, verified isUnlockWeapon, counters, ownership cache
local WT = { state = "off", blocker = nil, own_md = nil, last = {}, own = {},
             COUNTERS = { "calls", "blocked", "would_block", "already_hidden", "owned", "owned_unknown",
                          "retval_unreadable", "no_storage" },
             ORDER = { "mode", "state", "blocker", "counters" } }
local WC = {}
for _, n in ipairs(WT.COUNTERS) do WC[n] = 0 end

-- Field printer constants (see header). TABLES[i + 1] = candidate table of _SlotCandidates index i.
local FP = { TYPE = "app.sm72_037_10PropDriver", SIG = "lotteryPick()", PIN = 0x146897160, WM = "app.WeaponManager",
             OWN_SIG = "isUnlockWeapon(System.UInt32)", ISW_SIG = "isWeapon(System.UInt32)",
             AII = "app.AcquisitionItemInfo", GEN_SIG = "generateNewWeapon(System.UInt32)", LIST = "_SlotCandidates",
             TABLES = { "_FirstSlotCandidateTable", "_SecondSlotCandidateTable" }, MAX_LIST = 8, MAX_TABLE = 64 }
local FCOUNTERS = { "calls", "slots_keyed", "vanilla_no_keys", "owned", "replaced", "would_replace",
                   "no_replacement", "unreadable", "no_storage", "count_changed", "fallback_owned",
                   "fallback_other_slot" }
-- Printable gadget weapons, owned-weapon fallback in this order; never the primaries (Grip Gun 775612873, Pulse
-- Carbine 1028629837) nor the unresolved 3516715133.
local FALLBACK_OWNED = { 163051433, 2427932221, 860467045, 2620883957, 1504483110, 3613536690, 2600790876, 3320209826,
                         2629333698, 713657173, 3183340999, 4281100518, 494541585, 1107688515 }
local FIELD_ORDER = { "state", "hook", "blocker", "unresolved", "code_pointer", "weapon_keys_error",
                      "weapon_keys_loaded",
                      "weapon_keys_refused", "counters", "last_error" }

-- ---------------------------------------------------------------------------
-- State (plain data only)
-- ---------------------------------------------------------------------------
local S = { enabled = false, state = "off", blocker = nil, attempted = false, sdk = nil,
            thread = nil, call_original = nil, hide_ptr = nil, own_md = nil, hook = "off", unresolved = {},
            code_pointer = nil, last_error = nil, env = {} }
local C = {}
for _, n in ipairs(COUNTERS) do C[n] = 0 end
local _ring, _count, _seq = {}, 0, 0
local _keys, _keys_error = nil, "not_loaded"           -- _keys = { set = {id=true}, n, refused }
local _keys_text, _keys_parsed, _keys_parse_err, _keys_written, _keys_t = nil, nil, nil, nil, nil
local _keys_logged = nil                                -- last logged key state ("loaded:n:refused" | error)
local _own = {}                                         -- id -> { v = bool, t = os.clock }
local _last = {}                                        -- id -> last logged decision
-- field hook: own state (independent of S.state / S.hook), counters, ownership cache, last decision per slot id
local F = { state = "off", hook = "off", blocker = nil, code_pointer = nil, unresolved = {}, own_md = nil,
            isw_md = nil, gen_md = nil, last_error = nil }
local FC = {}
for _, n in ipairs(FCOUNTERS) do FC[n] = 0 end
local _wown, _flast = {}, {}

local util = require("pragmata_ap.util")
local clock = util.clock

local function ms(t) return math.floor(t * 1000) end

local function int(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) or v == math.huge or v == -math.huge then return nil end
    if math.tointeger ~= nil then return math.tointeger(v) or v end
    return v
end

local function u32(v)
    v = int(v)
    if v == nil then return nil end
    if v >= 0 and v <= TWO32 - 1 then return v end
    if v >= -2147483648 and v < 0 then return v + TWO32 end   -- sign-extended uint
    return nil
end

local full_name = util.full_name

-- hook arg / retval (void*) -> low 32 bits as a plain number, or nil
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

-- One event per perk when its decision changes (counters count every call).
local function decide(id, decision, vanilla, now)
    if _last[id] == decision then return end
    _last[id] = decision
    emit({ t = ms(now), kind = "decision", perk_id = id, decision = decision, vanilla = vanilla })
end

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
-- opts = { enabled } (strict boolean).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    if not S.enabled then S.state, S.blocker, F.state, F.blocker = "off", nil, "off", nil
    elseif not S.attempted then
        S.state, S.blocker, F.state, F.blocker = "unverified", "pending_install", "unverified", "pending_install"
    end
    return S.enabled
end

function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

-- ---------------------------------------------------------------------------
-- Key file (M.poll from the entry's frame-driven poll; never inside a hook)
-- ---------------------------------------------------------------------------
-- doc (decoded JSON table) -> { set, n, refused }, or nil + error string.
function M.parse_keys(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local l = doc.pool_perk_ids
    if l == nil then l = {} end                         -- older runner: nothing blocked
    if type(l) ~= "table" then return nil, "bad_pool_perk_ids" end
    local out = { set = {}, n = 0, refused = 0, wset = {}, wn = 0, wrefused = 0, werror = nil }
    for i = 1, math.min(#l, KEYS_CAP) do
        local id = u32(l[i])
        if id ~= nil and id ~= 0 then
            if STORY[id] or not BASE[id] then out.refused = out.refused + 1   -- story / non-base perks: never
            elseif not out.set[id] then out.set[id] = true; out.n = out.n + 1 end
        end
    end
    -- field printer weapon set: missing = nothing blocked; a non-list field blocks nothing (the perk set is unaffected)
    local w = doc.blocked_print_weapon_ids
    if w ~= nil and type(w) ~= "table" then out.werror = "bad_blocked_print_weapon_ids"; w = nil end
    for i = 1, math.min(w ~= nil and #w or 0, KEYS_CAP) do
        local id = u32(w[i])
        if id == nil or id == 0 then out.wrefused = out.wrefused + 1
        elseif not out.wset[id] then out.wset[id] = true; out.wn = out.wn + 1 end
    end
    return out
end

local function keys_clear(err) _keys, _keys_error = nil, err end

local function load_keys()
    local open = S.env.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then _keys_text = nil; keys_clear("missing"); return end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then _keys_text = nil; keys_clear("unreadable"); return end
    if #data > KEYS_MAX_READ then _keys_text = nil; keys_clear("too_large"); return end
    if data ~= _keys_text then                          -- changed: re-parse (else reuse the parse, re-check age)
        _keys_text = data
        _keys_parsed, _keys_parse_err, _keys_written = nil, nil, nil
        local loader = S.env.json_load
        if loader == nil and type(json) == "table" then loader = json.load_file end
        if type(loader) ~= "function" then _keys_parse_err = "json_unavailable"
        else
            local jok, doc = pcall(loader, KEYS_PATH)
            if not jok then _keys_parse_err = "invalid_json"
            else
                _keys_parsed, _keys_parse_err = M.parse_keys(doc)
                if type(doc) == "table" then _keys_written = doc.written_at end
            end
        end
    end
    if _keys_parsed == nil then keys_clear(_keys_parse_err or "invalid_json"); return end
    local tf = S.env.time or os.time
    local tok, nowt = pcall(tf)
    local wa = _keys_written
    if type(wa) ~= "number" or wa ~= wa then keys_clear("written_at_missing"); return end
    if not tok or type(nowt) ~= "number" or nowt - wa > KEYS_MAX_AGE then keys_clear("written_at_stale"); return end
    _keys, _keys_error = _keys_parsed, nil
end

function M.poll()
    if not S.enabled then return end
    local now = clock()
    if _keys_t ~= nil and now >= _keys_t and now - _keys_t < KEYS_PERIOD then return end
    _keys_t = now
    local ok, err = pcall(load_keys)
    if not ok then keys_clear("load_error"); S.last_error = short("keys", err) end
    local tag = _keys ~= nil and ("loaded:" .. _keys.n .. ":" .. _keys.refused .. ":" .. _keys.wn .. ":"
                                  .. _keys.wrefused .. ":" .. tostring(_keys.werror)) or tostring(_keys_error)
    if tag ~= _keys_logged then                         -- key-file state change -> one event
        _keys_logged = tag
        emit({ t = ms(now), kind = "keys", reason = _keys ~= nil and "loaded" or _keys_error,
               n = _keys ~= nil and _keys.n or 0 })
    end
end

-- ---------------------------------------------------------------------------
-- Hook bodies (each runs inside the wrapper's pcall)
-- ---------------------------------------------------------------------------
local function storage()
    local ok, st = pcall(S.thread.get_hook_storage)
    if ok and type(st) == "table" then return st end
    return nil
end

-- true / false, or nil when unreadable (-> vanilla). Own pcall: a failed read never faults the module.
local function is_owned(id, now)
    local c = _own[id]
    if c ~= nil and now >= c.t and now - c.t < OWN_TTL then return c.v end
    local ok, v = pcall(function()
        local mgr = S.sdk.get_managed_singleton(RM)
        if mgr == nil then return nil end
        return S.own_md:call(mgr, id)
    end)
    if not ok or (v ~= true and v ~= false) then return nil end
    _own[id] = { v = v, t = now }
    return v
end

-- Shelter weapon tab: one event per weapon when its decision changes.
local function wdecide(id, decision, vanilla, now)
    if WT.last[id] == decision then return end
    WT.last[id] = decision
    emit({ t = ms(now), kind = "weapon_decision", weapon_id = id, decision = decision, vanilla = vanilla,
           log_only = WT.state ~= "armed" })
end

-- WeaponManager.isUnlockWeapon(id) for the weapon tab: true / false, or nil when unreadable. Own pcall + cache.
local function tab_weapon_owned(id, now)
    local c = WT.own[id]
    if c ~= nil and now >= c.t and now - c.t < OWN_TTL then return c.v end
    local ok, v = pcall(function()
        local mgr = S.sdk.get_managed_singleton(FP.WM)
        if mgr == nil then return nil end
        return WT.own_md:call(mgr, id)
    end)
    if not ok or (v ~= true and v ~= false) then return nil end
    WT.own[id] = { v = v, t = now }
    return v
end

-- PRE of a BASE Unlock call for a non-perk id (inside pre_body's pcall). Every id not in the blocked weapon set leaves
-- at the first test (no read).
-- Shelter weapon tab: a base Unlock call for a weapon id in blocked_print_weapon_ids (pooled, not received) whose
-- isUnlockWeapon reads exactly false and whose ReinforceManager.isUnlock is not true answers Hide, like a perk. The
-- weapons tab is assumed to ask getCurrentHideType(weapon id, Unlock, 1); weapon_decision events show whether it does.
-- SHELTER_WEAPON_MODE: "armed", "log_only" (would_block) or "off".
local function weapon_pre(st, id)
    local keys = _keys
    if keys == nil or keys.wn == 0 or not keys.wset[id] then return end
    WC.calls = WC.calls + 1
    local now = clock()
    local unlocked, rm_owned = tab_weapon_owned(id, now), is_owned(id, now)
    if unlocked == true or rm_owned == true then
        WC.owned = WC.owned + 1
        wdecide(id, "owned", nil, now)
        return
    end
    if unlocked ~= false then
        WC.owned_unknown = WC.owned_unknown + 1
        wdecide(id, "owned_unknown", nil, now)
        return
    end
    if st == nil then WC.no_storage = WC.no_storage + 1; wdecide(id, "no_storage", nil, now); return end
    st.pg_wid = id
end

-- POST of a weapon_pre-marked call. -> replacement retval, or nil = keep the original
local function weapon_post(id, retval)
    local now = clock()
    local v = prim(retval)
    if v == nil then
        WC.retval_unreadable = WC.retval_unreadable + 1; wdecide(id, "retval_unreadable", nil, now); return nil
    end
    if v == HIDE then WC.already_hidden = WC.already_hidden + 1; wdecide(id, "already_hidden", v, now); return nil end
    if WT.state ~= "armed" then WC.would_block = WC.would_block + 1; wdecide(id, "would_block", v, now); return nil end
    WC.blocked = WC.blocked + 1
    wdecide(id, "blocked", v, now)
    return S.hide_ptr
end

-- Perk grid: ui5100.setupGrid asks getCurrentHideType per perk with the base Unlock action 0x51A97B3C (level 1) and
-- the Level action, and drops a not-owned perk whose base answer is Hide. Only base calls for pooled, not-owned
-- perks are rewritten (blocked = pool_perk_ids and BASE_IDS minus STORY_PERK_IDS); upgrades open by themselves once
-- the base is delivered.
-- purchase() does not re-check, so this is an offer gate: a grid built before the gate changed stays until rebuilt.
local function pre_body(args)
    C.calls = C.calls + 1
    local st = storage()
    if st ~= nil then st.pg_id, st.pg_wid = nil, nil end -- this invocation decides afresh
    if prim(args[4]) ~= ACTION_UNLOCK then return end   -- Level actions (upgrades) and anything else: untouched
    local id = prim(args[3])
    if id == nil then return end
    if not BASE[id] then
        if WT.state == "armed" or WT.state == "log_only" then weapon_pre(st, id) end
        return
    end
    C.base_calls = C.base_calls + 1
    local keys = _keys
    if keys == nil then C.vanilla_no_keys = C.vanilla_no_keys + 1; return end
    if not keys.set[id] then C.vanilla_not_in_pool = C.vanilla_not_in_pool + 1; return end
    local now = clock()
    local owned = is_owned(id, now)
    if owned == true then
        C.vanilla_owned = C.vanilla_owned + 1
        decide(id, "owned", nil, now)
        return
    end
    if owned ~= false then
        C.owned_unknown = C.owned_unknown + 1
        decide(id, "owned_unknown", nil, now)
        return
    end
    if st == nil then C.no_storage = C.no_storage + 1; decide(id, "no_storage", nil, now); return end
    st.pg_id = id
end

-- -> replacement retval, or nil = keep the original
local function post_body(retval)
    local st = storage()
    if st == nil then return nil end
    local wid = st.pg_wid
    if wid ~= nil then
        st.pg_wid = nil
        return weapon_post(wid, retval)
    end
    local id = st.pg_id
    if id == nil then return nil end
    st.pg_id = nil
    local now = clock()
    local v = prim(retval)
    if v == nil then
        C.retval_unreadable = C.retval_unreadable + 1; decide(id, "retval_unreadable", nil, now); return nil
    end
    if v == HIDE then C.already_hidden = C.already_hidden + 1; decide(id, "already_hidden", v, now); return nil end
    C.blocked = C.blocked + 1
    decide(id, "blocked", v, now)
    return S.hide_ptr
end

local function active() return S.state == "armed" end

local function make_pre()
    return function(args)
        if active() then
            local ok, err = pcall(pre_body, args)
            if not ok then fault("pre_error", err) end
        end
        return S.call_original
    end
end

local function make_post()
    return function(retval)
        if active() then
            local ok, v = pcall(post_body, retval)
            if not ok then fault("post_error", v)
            elseif v ~= nil then return v end
        end
        return retval
    end
end

-- ---------------------------------------------------------------------------
-- Field printer hook bodies (each runs inside its wrapper's pcall; an error faults only the field hook)
-- ---------------------------------------------------------------------------
local function ffault(where, err)
    F.state, F.blocker = "faulted", where
    F.last_error = short(where, err)
    pcall(emit, { t = ms(clock()), kind = "field_fault", reason = where })
end

-- One event per (slot, weapon) when its decision / replacement changes (counters count every call).
local function fdecide(slot, id, decision, rep, now, source)
    local k, v = tostring(slot) .. ":" .. tostring(id), decision .. ":" .. tostring(rep) .. ":" .. tostring(source)
    if _flast[k] == v then return end
    _flast[k] = v
    emit({ t = ms(now), kind = "field_decision", slot = slot, weapon_id = id, replacement = rep, source = source,
           decision = decision,
           log_only = FIELD_PRINTER_MODE ~= "armed" })
end

-- WeaponManager.isUnlockWeapon(id): true / false, or nil when unreadable. Own pcall.
local function weapon_owned(id, now)
    local c = _wown[id]
    if c ~= nil and now >= c.t and now - c.t < OWN_TTL then return c.v end
    local ok, v = pcall(function()
        local mgr = S.sdk.get_managed_singleton(FP.WM)
        if mgr == nil then return nil end
        return F.own_md:call(mgr, id)
    end)
    if not ok or (v ~= true and v ~= false) then return nil end
    _wown[id] = { v = v, t = now }
    return v
end

-- app.AcquisitionItemInfo -> _WeaponInfo._ID (u32), nil for a non-weapon entry
local function wid_of(info)
    if info == nil then return nil end
    local wi = info:get_field("_WeaponInfo")
    if wi == nil then return nil end
    return u32(wi:get_field("_ID"))
end

-- First entry of slot i's own candidate table that is a weapon, not blocked and not any offered id; else nil.
-- Field printer: triggerProcess runs lotteryPick only while _SlotCandidates is empty; it fills one entry per slot, and
-- the menu and the granted weapon come from those entries. A POST rewrite of a blocked, not-owned weapon replaces
-- the element (List.set_Item with generateNewWeapon) by, in order: the first eligible entry of the slot's own table,
-- an owned fallback weapon (FALLBACK_OWNED), or the other slot's offer. With nothing eligible the offer stays vanilla.
-- changes. FIELD_PRINTER_MODE other than "armed" logs would_replace without writing.
local function pick_replacement(this, i, ids, n, keys, now)
    local tname = FP.TABLES[i + 1]
    if tname == nil then return nil end
    local arr = this:get_field(tname)
    local size = arr ~= nil and int(arr:get_size()) or nil
    if size == nil or size <= 0 then return nil end
    for j = 0, math.min(size, FP.MAX_TABLE) - 1 do
        local ok, cid = pcall(function()
            local e = arr:get_element(j)
            local item = e ~= nil and e:get_field("_Item") or nil
            return item ~= nil and u32(item:get_field("_ID")) or nil
        end)
        if ok and cid ~= nil and cid ~= 0 then
            local dup = false
            for k = 0, n - 1 do if ids[k] == cid then dup = true end end    -- this slot's blocked id + the other slot
            if not dup and (not keys.wset[cid] or weapon_owned(cid, now) == true) then
                local wok, isw = pcall(function() return F.isw_md:call(nil, cid) end)
                if wok and isw == true then return cid end
            end
        end
    end
    return nil
end

local function field_pre_body(args)
    FC.calls = FC.calls + 1
    local st = storage()
    if st == nil then FC.no_storage = FC.no_storage + 1; return end
    st.fp_this = nil                                    -- this invocation decides afresh
    local keys = _keys
    if keys == nil or keys.wn == 0 then FC.vanilla_no_keys = FC.vanilla_no_keys + 1; return end
    st.fp_this = args[2]                                -- the driver pointer, for this call's POST only
end

local function field_post_body()
    local st = storage()
    if st == nil then return end
    local ptr = st.fp_this
    st.fp_this = nil
    if ptr == nil then return end
    local keys, now = _keys, clock()
    if keys == nil or keys.wn == 0 then FC.vanilla_no_keys = FC.vanilla_no_keys + 1; return end
    local rok, this, list, n = pcall(function()
        local o = S.sdk.to_managed_object(ptr)
        local l = o ~= nil and o:get_field(FP.LIST) or nil
        return o, l, l ~= nil and int(l:call("get_Count")) or nil
    end)
    if not rok or this == nil or list == nil or n == nil or n < 0 or n > FP.MAX_LIST then
        FC.unreadable = FC.unreadable + 1
        fdecide(nil, nil, "unreadable", nil, now)
        return
    end
    local ids = {}
    for i = 0, n - 1 do
        local ok, id = pcall(function() return wid_of(list:call("get_Item", i)) end)
        if ok then ids[i] = id end
    end
    local wrote = false
    local function offered(cid)
        for k = 0, n - 1 do if ids[k] == cid then return true end end
        return false
    end
    local function is_weapon(cid)
        local wok, isw = pcall(function() return F.isw_md:call(nil, cid) end)
        return wok and isw == true
    end
    -- the single write path: set_Item of generateNewWeapon(rep) into slot i, verified by read-back
    local function write_slot(i, rid)
        local wok, done = pcall(function()
            local new = F.gen_md:call(nil, rid)
            if wid_of(new) ~= rid then return false end
            wrote = true
            list:call("set_Item", i, new)
            return wid_of(list:call("get_Item", i)) == rid
        end)
        return wok and done
    end
    -- decide + (armed) write; ids[i] always holds the slot's effective offer afterwards (also in log-only)
    local function apply(i, id, rid, src)
        if FIELD_PRINTER_MODE ~= "armed" then
            FC.would_replace = FC.would_replace + 1
            fdecide(i, id, "would_replace", rid, now, src)
        elseif write_slot(i, rid) then
            FC.replaced = FC.replaced + 1
            fdecide(i, id, "replaced", rid, now, src)
        else
            FC.no_replacement = FC.no_replacement + 1
            fdecide(i, id, "replace_failed", rid, now, src)
            return
        end
        if src == "owned" then FC.fallback_owned = FC.fallback_owned + 1
        elseif src == "other_slot" then FC.fallback_other_slot = FC.fallback_other_slot + 1 end
        ids[i] = rid
    end
    local unresolved = {}
    for i = 0, n - 1 do                                 -- pass 1: own table, then the owned gadget list
        local id = ids[i]
        if id ~= nil and keys.wset[id] then
            FC.slots_keyed = FC.slots_keyed + 1
            if weapon_owned(id, now) == true then
                FC.owned = FC.owned + 1
                fdecide(i, id, "owned", nil, now)
            else                                        -- not owned, or unreadable: the runner says not received
                local rid, src = pick_replacement(this, i, ids, n, keys, now), "table"
                if rid == nil then
                    src = "owned"
                    for _, cid in ipairs(FALLBACK_OWNED) do
                        if not offered(cid) and weapon_owned(cid, now) == true and is_weapon(cid) then
                            rid = cid; break
                        end
                    end
                end
                if rid == nil then unresolved[#unresolved + 1] = i else apply(i, id, rid, src) end
            end
        end
    end
    for _, i in ipairs(unresolved) do                   -- pass 2: duplicate the other slot's current (allowed) offer
        local id, rid = ids[i], nil
        for k = 0, n - 1 do
            local cid = ids[k]
            if k ~= i and rid == nil and cid ~= nil and cid ~= id
               and (not keys.wset[cid] or weapon_owned(cid, now) == true) then
                rid = cid
            end
        end
        if rid == nil then
            FC.no_replacement = FC.no_replacement + 1
            fdecide(i, id, "no_replacement", nil, now)
        else
            apply(i, id, rid, "other_slot")
        end
    end
    if wrote then
        local cok, n2 = pcall(function() return int(list:call("get_Count")) end)
        if not cok or n2 ~= n then FC.count_changed = FC.count_changed + 1 end
    end
end

local function factive() return F.state == "armed" or F.state == "log_only" end

local function fmake_pre()
    return function(args)
        if factive() then
            local ok, err = pcall(field_pre_body, args)
            if not ok then ffault("field_pre_error", err) end
        end
        return S.call_original
    end
end

local function fmake_post()
    return function(retval)
        if factive() then
            local ok, err = pcall(field_post_body)
            if not ok then ffault("field_post_error", err) end
        end
        return retval
    end
end

-- ---------------------------------------------------------------------------
-- Install (one-shot, never retried; from the entry's world-loaded poll)
-- ---------------------------------------------------------------------------
-- nil when md is a method of `decl` (default app.ReinforceManager; non-static unless `static`) with exactly these
-- param / return type names, else a reason.
local function verify(md, params, ret, decl, static)
    local ok, why = pcall(function()
        if md:is_static() ~= (static == true) then return "static" end
        if md:get_num_params() ~= #params then return "arity" end
        local pts = md:get_param_types()
        for i, want in ipairs(params) do
            if full_name(pts and pts[i]) ~= want then return "param" .. i end
        end
        if full_name(md:get_return_type()) ~= ret then return "return_type" end
        if full_name(md:get_declaring_type()) ~= (decl or RM) then return "declaring_type" end
        return nil
    end)
    if not ok then return "verify_error" end
    return why
end

-- Field printer hook install: own checks / state; never touches S.state or S.hook (and the perk path never touches F).
local function field_install(deps)
    local function no(why, what)
        F.state, F.blocker, F.hook = "unverified", why, "unverified"
        if what ~= nil then F.unresolved[#F.unresolved + 1] = what end
        emit({ t = ms(clock()), kind = "field_install", reason = why, log_only = FIELD_PRINTER_MODE ~= "armed" })
    end
    local ok, err = pcall(function()
        local sdk_ = type(deps) == "table" and deps.sdk or nil
        local th = type(deps) == "table" and deps.thread or nil
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_int64) ~= "function"
                or type(sdk_.find_type_definition) ~= "function" or type(sdk_.get_managed_singleton) ~= "function"
                or type(sdk_.to_managed_object) ~= "function" or type(sdk_.PreHookResult) ~= "table" then
            return no("sdk_unavailable")
        end
        if type(th) ~= "table" or type(th.get_hook_storage) ~= "function" then return no("hook_storage_unavailable") end
        S.sdk, S.thread, S.call_original = sdk_, th, sdk_.PreHookResult.CALL_ORIGINAL
        local lp = FP.TYPE .. ".lotteryPick"
        local tok, td = pcall(sdk_.find_type_definition, FP.TYPE)
        if not tok or td == nil then return no("type_unresolved", FP.TYPE) end
        local mok, md = pcall(function() return td:get_method(FP.SIG) end)
        if not mok or md == nil then return no("lottery_pick_unresolved", lp) end
        local why = verify(md, {}, "System.Void", FP.TYPE)
        if why ~= nil then return no("lottery_pick_" .. why, lp) end
        local aok, a = pcall(function() return sdk_.to_int64(md:get_function()) end)
        F.code_pointer = aok and int(a) or nil
        if F.code_pointer ~= FP.PIN then return no("code_pointer", lp) end
        local wok, wtd = pcall(sdk_.find_type_definition, FP.WM)
        if not wok or wtd == nil then return no("weapon_manager_unresolved", FP.WM) end
        local ook, omd = pcall(function() return wtd:get_method(FP.OWN_SIG) end)
        if not ook or omd == nil then return no("is_unlock_weapon_unresolved", FP.WM .. ".isUnlockWeapon") end
        why = verify(omd, { "System.UInt32" }, "System.Boolean", FP.WM)
        if why ~= nil then return no("is_unlock_weapon_" .. why, FP.WM .. ".isUnlockWeapon") end
        local iok, imd = pcall(function() return wtd:get_method(FP.ISW_SIG) end)
        if not iok or imd == nil then return no("is_weapon_unresolved", FP.WM .. ".isWeapon") end
        why = verify(imd, { "System.UInt32" }, "System.Boolean", FP.WM, true)
        if why ~= nil then return no("is_weapon_" .. why, FP.WM .. ".isWeapon") end
        if FIELD_PRINTER_MODE == "armed" then   -- the replacement constructor must resolve
            local gen = FP.AII .. ".generateNewWeapon"
            local atok, atd = pcall(sdk_.find_type_definition, FP.AII)
            if not atok or atd == nil then return no("generate_new_weapon_unresolved", gen) end
            local gok, gmd = pcall(function() return atd:get_method(FP.GEN_SIG) end)
            if not gok or gmd == nil then return no("generate_new_weapon_unresolved", gen) end
            why = verify(gmd, { "System.UInt32" }, FP.AII, FP.AII, true)
            if why ~= nil then return no("generate_new_weapon_" .. why, gen) end
            F.gen_md = gmd
        end
        F.own_md, F.isw_md = omd, imd
        if not pcall(sdk_.hook, md, fmake_pre(), fmake_post()) then return no("hook_failed", lp) end
        F.hook = "armed"
        F.state, F.blocker = FIELD_PRINTER_MODE ~= "armed" and "log_only" or "armed", nil
        emit({ t = ms(clock()), kind = "field_install", reason = F.state, log_only = F.state == "log_only" })
    end)
    if not ok then
        F.state, F.blocker, F.hook = "unverified", "install_error", "unverified"
        F.last_error = short("field_install", err)
    end
end

-- deps = { sdk, thread }. Perk hook first, then the field hook; each has its own pcall and state.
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
        local th = type(deps) == "table" and deps.thread or nil
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_int64) ~= "function"
                or type(sdk_.find_type_definition) ~= "function" or type(sdk_.get_managed_singleton) ~= "function"
                or type(sdk_.PreHookResult) ~= "table" then
            return no("sdk_unavailable")
        end
        if type(th) ~= "table" or type(th.get_hook_storage) ~= "function" then return no("hook_storage_unavailable") end
        S.sdk, S.thread, S.call_original = sdk_, th, sdk_.PreHookResult.CALL_ORIGINAL
        do                                              -- the replacement value (Hide = 0) must be constructible
            local pok, p = false, nil
            if type(sdk_.to_ptr) == "function" then pok, p = pcall(sdk_.to_ptr, HIDE) end
            if not pok or p == nil then return no("to_ptr_unavailable") end
            S.hide_ptr = p
        end
        local tok, td = pcall(sdk_.find_type_definition, RM)
        if not tok or td == nil then return no("type_unresolved", RM) end
        local mok, md = pcall(function() return td:get_method(HIDE_SIG) end)
        if not mok or md == nil then return no("get_current_hide_type_unresolved", RM .. ".getCurrentHideType") end
        local why = verify(md, HIDE_PARAMS, HIDE_RET)
        if why ~= nil then return no("get_current_hide_type_" .. why, RM .. ".getCurrentHideType") end
        local aok, a = pcall(function() return sdk_.to_int64(md:get_function()) end)
        S.code_pointer = aok and int(a) or nil
        if S.code_pointer ~= PIN_GET_HIDE then return no("code_pointer", RM .. ".getCurrentHideType") end
        local ook, omd = pcall(function() return td:get_method(OWN_SIG) end)
        if not ook or omd == nil then return no("is_unlock_unresolved", RM .. ".isUnlock") end
        why = verify(omd, { "System.UInt32" }, "System.Boolean")
        if why ~= nil then return no("is_unlock_" .. why, RM .. ".isUnlock") end
        S.own_md = omd
        -- Shelter weapon tab piece: verified before the hook goes in; a failure disables only this piece
        WT.state, WT.blocker = "off", nil
        if SHELTER_WEAPON_MODE == "armed" or SHELTER_WEAPON_MODE == "log_only" then
            local wok, wwhy = pcall(function()
                local wtd = sdk_.find_type_definition(FP.WM)
                if wtd == nil then return "weapon_manager_unresolved" end
                local omd2 = wtd:get_method(FP.OWN_SIG)
                if omd2 == nil then return "is_unlock_weapon_unresolved" end
                local vwhy = verify(omd2, { "System.UInt32" }, "System.Boolean", FP.WM)
                if vwhy ~= nil then return "is_unlock_weapon_" .. vwhy end
                WT.own_md = omd2
                return nil
            end)
            if not wok then WT.state, WT.blocker = "unverified", "verify_error"
            elseif wwhy ~= nil then WT.state, WT.blocker = "unverified", wwhy
            else WT.state = SHELTER_WEAPON_MODE ~= "armed" and "log_only" or "armed" end
        end
        if not pcall(sdk_.hook, md, make_pre(), make_post()) then
            WT.state, WT.blocker = "unverified", "hook_failed"
            return no("hook_failed", RM .. ".getCurrentHideType")
        end
        S.hook = "armed"
        S.state, S.blocker = "armed", nil
        emit({ t = ms(clock()), kind = "install", reason = S.state })
    end)
    if not ok then
        S.state, S.blocker, S.hook = "unverified", "install_error", "unverified"
        S.last_error = short("install", err)
    end
    field_install(deps)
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
    local cand = {}
    if _keys ~= nil then
        for _, id in ipairs(BASE_IDS) do if _keys.set[id] then cand[#cand + 1] = id end end
    end
    local unresolved = {}
    for i, v in ipairs(S.unresolved) do unresolved[i] = v end
    local fcounters, funres = { __order = FCOUNTERS }, {}
    for _, n in ipairs(FCOUNTERS) do fcounters[n] = FC[n] end
    for i, v in ipairs(F.unresolved) do funres[i] = v end
    local field = { __order = FIELD_ORDER, state = F.state, hook = F.hook, blocker = F.blocker, unresolved = funres,
                    code_pointer = F.code_pointer,
                    weapon_keys_error = _keys ~= nil and _keys.werror or _keys_error,
                    weapon_keys_loaded = _keys ~= nil and _keys.wn or 0,
                    weapon_keys_refused = _keys ~= nil and _keys.wrefused or 0,
                    counters = fcounters, last_error = F.last_error }
    local wcounters = { __order = WT.COUNTERS }
    for _, n in ipairs(WT.COUNTERS) do wcounters[n] = WC[n] end
    local wtab = { __order = WT.ORDER, mode = SHELTER_WEAPON_MODE, state = WT.state, blocker = WT.blocker,
                   counters = wcounters }
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, state = S.state,
             blocker = S.blocker, boot_id = type(boot_id) == "string" and boot_id or nil, hook = S.hook,
             unresolved = unresolved, code_pointer = S.code_pointer, keys_error = _keys_error,
             keys_loaded = _keys ~= nil and _keys.n or 0, keys_refused = _keys ~= nil and _keys.refused or 0,
             candidates = cand, counters = counters, last_error = S.last_error, field_hook = field, weapon_tab = wtab,
             next_seq = _seq, events = events }
end

function M.status()
    return { enabled = S.enabled, state = S.state, blocker = S.blocker, attempted = S.attempted,
             keys_error = _keys_error, last_error = S.last_error, field_state = F.state, field_blocker = F.blocker }
end

M._internals = {
    SCHEMA = SCHEMA, KEYS_PATH = KEYS_PATH, BASE_IDS = BASE_IDS, STORY_PERK_IDS = STORY_PERK_IDS,
    PIN_GET_HIDE = PIN_GET_HIDE, ACTION_UNLOCK = ACTION_UNLOCK, OWN_TTL = OWN_TTL, KEYS_MAX_AGE = KEYS_MAX_AGE,
    PIN_LOTTERY_PICK = FP.PIN,
    env = function(e) S.env = type(e) == "table" and e or {} end,
}

return M
