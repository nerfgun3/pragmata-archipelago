-- pragmata_ap.weapon_state_guard: clears the "acquired" bit (0x80) that a boss-arena or sim weapon pickup leaves on a
-- weapon unit, so the Unit Printer and the rack rules do not treat an undelivered AP weapon as owned. Optional (entry
-- flag WEAPON_STATE_GUARD_ENABLED); loading performs no SDK call.
-- Called by the entry poll and by stamp_gate, weapon_pickup_observer and the pickup rules (owned, unit_bits,
-- restore_exact). Reads the runner's suppress_keys.json (blocked_print_weapon_ids, blocked_node_perk_ids) and the
-- observer snapshot. Writes observer.json block weapon_state_guard (schema pragmata.weapon_state_guard/1).
-- Safety: fails closed. The only write is set_field on the verified StateBits field of one unit, never more than the
-- 0x80 bit; no hooks, no purchase, unlock, GUI or save calls, no file writes. A unit with bit 0x01 (Has) is never
-- cleared. The write is kept by the player's next save.

local M = {}

local SCHEMA        = "pragmata.weapon_state_guard/1"
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_PERIOD   = 1.0  -- s between key-file reads (same as printer_gate / reward_gate)
local KEYS_MAX_READ = 1048576    -- bytes
local KEYS_MAX_AGE  = 300  -- s; written_at missing/older = runner gone = nothing restored
local KEYS_CAP      = 64         -- blocked weapon ids read
local ACQUIRED      = 0x80  -- app.StateManager.Bit Acquired = 7; the rack rule's ownership bit
local RESTORE_MASK  = 0x85       -- bits an exact restore may remove (Acquired | New | Has)
local PHASE_PLAY    = 20         -- InGameModePhase.InGamePlay
local SIM_SUB_MODE  = 350128738  -- campaign sub mode inside a training sim (bridge/training_sim.py SIM_SUB_MODE_HASH)
local SIM_SCENES    = { [1130435072] = true, [2900392339] = true }   -- bridge/training_sim.py SIM_SCENES
local SIM_SENTINEL  = 2870192522 -- bridge/training_sim.py SIM_SENTINEL_RESOURCE (sim sandbox inventory)
local SIM_MAX_RES   = 4          -- bridge/training_sim.py SIM_MAX_RESOURCES
local HAS_BIT       = 0x01  -- app.StateManager.Bit Has = 0: a unit with it is never cleared
local WRITE_PHASES  = { [7] = true }  -- allow-list: InGameModePhase ActivateCharacterCostume (save loads and sim exits)
local LEARN_PERIOD  = 1.0        -- s between owned-set reads in trusted gameplay polls
local LEARN_STREAK  = 2          -- consecutive trusted polls before the owned set learns
local NODE_CAP      = 16         -- blocked node ids read
local NODE_MASK     = RESTORE_MASK  -- bits a sim node residue may add (Acquired | New | Has)
local PERK_CAP      = 256        -- snapshot enhance_levels rows read
local NODE_EXIT_MAX = 10.0  -- s after the last sim poll: the sim-exit write window closes
local RING_CAP      = 64
local MAX_ERR       = 120
local U32           = 4294967295
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"
local SM, UNIT, WM  = "app.StateManager", "app.StateManager.Unit", "app.WeaponManager"
-- Same as outfit_unlock.lua FIND / FIELDS (REField offset = TDB offset + 0x10).
local FIND          = { sig = "findUnit(System.UInt32)", name = "findUnit", pin = 0x144F138F0 }
local FIELDS        = { { key = "hash", name = "Hash", offset = 0x10 },
                        { key = "bits", name = "StateBits", offset = 0x14 } }
local OWN_SIG       = "isUnlockWeapon(System.UInt32)"
-- never touched: the unresolved DLC weapon always; Shockwave Gun / Stasis Net unless story weapons are randomized
-- (same ids as weapon_pickup_observer's excluded weapons; tutorial gating)
local ALWAYS_EXCLUDED = { 3516715133 }
local STORY_WEAPON_IDS = { 163051433, 2427932221 }

local TOTALS = { "cleared", "unlocked", "unlock_unknown", "failed", "restored",
                 "restore_skipped", "skipped_owned", "skipped_has_bit", "learned", "node_residue", "node_restored",
                 "node_retired", "node_dropped", "node_skipped" }
local EVENT_ORDER = { "seq", "t", "kind", "id", "action", "old_bits", "new_bits", "reason", "phase" }
local BLOCK_ORDER = { "schema", "enabled", "state", "blocker", "boot_id", "code_pointer", "sim", "window",
                      "keys_error", "watch", "excluded", "owned", "received", "node_keys_error",
                      "nodes", "node_owned", "node_received", "node_residue", "node_exit", "node_window", "passes",
                      "totals", "last_error", "next_seq", "truncated", "events" }

local S = { enabled = false, story = false, state = "off", blocker = nil, attempted = false,
            sdk = nil, find = nil, fld = nil, own_md = nil, code_pointer = nil, excluded = {}, watch = {},
            keys_error = "not_loaded", keys_t = nil, keys_text = nil, keys_parsed = nil, keys_parse_err = nil,
            keys_written = nil, keys_scope = nil, keys_listed = false, sim = nil, window = nil, passes = 0,
            totals = {}, last = {}, last_error = nil, seq = 0, truncated = false, ring = {}, env = {},
            owned = {}, received = {}, seen = {}, scope = nil, qual = 0, learn_t = nil,
            -- sim node restore (see header)
            nodes = {}, node_parsed = nil, node_parse_err = nil, node_keys_error = nil,
            node_listed = false, node_seen = {}, node_received = {}, node_owned = {}, node_pre = {}, node_res = {},
            node_tb = {}, node_exit = false, node_exit_t = nil, node_window = nil, node_last = {} }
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
local function uint(v)
    if type(v) ~= "number" or v ~= v or v < 0 or v > U32 or v ~= math.floor(v) then return nil end
    return v
end
local function u32(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    if v >= 0 and v <= U32 then return v end
    if v >= -2147483648 and v < 0 then return v + U32 + 1 end   -- sign-extended uint
    return nil
end
local full_name = util.full_name
local function has_bit(bits, b) return math.floor(bits / b) % 2 == 1 end
-- a AND b for 32-bit non-negative integers (arithmetic only: no bit library / operator dependency)
local function band(a, b)
    local r, p = 0, 1
    for _ = 1, 32 do
        if a % 2 == 1 and b % 2 == 1 then r = r + p end
        a, b, p = math.floor(a / 2), math.floor(b / 2), p * 2
    end
    return r
end
local function set_of(l) local s = {} for _, v in ipairs(l) do s[v] = true end return s end

local function emit(e)
    e.seq, e.__order = S.seq, EVENT_ORDER
    S.seq = S.seq + 1
    S.ring[#S.ring + 1] = e
    if #S.ring > RING_CAP then table.remove(S.ring, 1); S.truncated = true end
end

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
-- opts = { enabled, story_weapons_randomized } (strict booleans).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled, S.story = opts.enabled == true, opts.story_weapons_randomized == true
    S.excluded = set_of(ALWAYS_EXCLUDED)
    if not S.story then for _, w in ipairs(STORY_WEAPON_IDS) do S.excluded[w] = true end end
    if not S.enabled then S.state, S.blocker = "off", nil
    elseif not S.attempted then S.state, S.blocker = "pending", "pending_install" end
    return S.enabled
end
function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end
local function armed() return S.enabled and S.state == "armed" end

-- ---------------------------------------------------------------------------
-- Training-sim state (pure; same signals as bridge/training_sim.py campaign sub-mode + sim scenes)
-- ---------------------------------------------------------------------------
function M.sim_state(snap)
    if type(snap) ~= "table" then return nil end
    local sim = nil
    local cs = snap.campaign_state
    if type(cs) == "table" and cs.known == true and type(cs.fields) == "table"
            and type(cs.fields.sub_mode_hash) == "number" then
        sim = cs.fields.sub_mode_hash == SIM_SUB_MODE
    end
    local sc = snap.scene
    if sim ~= true and type(sc) == "table" and type(sc.current_hashes) == "table" then
        for _, h in ipairs(sc.current_hashes) do if SIM_SCENES[h] then sim = true end end
    end
    -- the sim sandbox inventory (positive signal only; a real inventory holds far more than SIM_MAX_RES resources)
    local inv = snap.inventory
    if sim ~= true and type(inv) == "table" and inv.known == true and type(inv.resources) == "table"
            and #inv.resources > 0 and #inv.resources <= SIM_MAX_RES then
        for _, r in ipairs(inv.resources) do
            if type(r) == "table" and r.id == SIM_SENTINEL then sim = true end
        end
    end
    return sim
end

-- snapshot weapon_levels (PurchaseWeaponInfo._Unlock) -> set of ids reading unlocked == true (empty when unknown)
local function levels_unlocked(snap)
    local out = {}
    local wl = type(snap) == "table" and snap.weapon_levels or nil
    if type(wl) ~= "table" or wl.known ~= true or type(wl.weapons) ~= "table" then return out end
    for i = 1, math.min(#wl.weapons, KEYS_CAP) do
        local r = wl.weapons[i]
        if type(r) == "table" and r.unlocked == true and uint(r.weapon_id) ~= nil then out[r.weapon_id] = true end
    end
    return out
end

-- ---------------------------------------------------------------------------
-- Key file (from poll only; never inside a hook). Same rules as printer_gate.lua.
-- ---------------------------------------------------------------------------
-- doc -> sorted watch list (blocked, not excluded), or nil + error.
function M.parse_keys(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local l = doc.blocked_print_weapon_ids
    if l == nil then return {} end                      -- every pooled weapon received (or older runner): nothing
    if type(l) ~= "table" then return nil, "bad_blocked_print_weapon_ids" end
    local out, seen = {}, {}
    for i = 1, math.min(#l, KEYS_CAP) do
        local id = u32(l[i])
        if id ~= nil and id ~= 0 and not seen[id] and not S.excluded[id] then
            seen[id] = true
            out[#out + 1] = id
        end
    end
    table.sort(out)
    return out
end

-- doc -> sorted blocked node perk ids (pooled hacking nodes without an AP receipt, not owned), or nil + error.
function M.parse_node_keys(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local l = doc.blocked_node_perk_ids
    if l == nil then return {} end                      -- every pooled node received (or older runner): nothing
    if type(l) ~= "table" then return nil, "bad_blocked_node_perk_ids" end
    local out, seen = {}, {}
    for i = 1, math.min(#l, NODE_CAP) do
        local id = u32(l[i])
        if id ~= nil and id ~= 0 and not seen[id] then
            seen[id] = true
            out[#out + 1] = id
        end
    end
    table.sort(out)
    return out
end

local function keys_clear(err) S.watch, S.nodes, S.keys_error = {}, {}, err end

-- AP-received ids (sticky per seed / slot): listed in a valid key file before, absent from a later non-empty list. An
-- absent / empty list proves nothing (every weapon received or the runner's receipts unreadable: its fail-open).
-- Nodes: the same rule on blocked_node_perk_ids (the runner also unlists an owned node: never touched either way).
local function note_received(now)
    if S.keys_scope ~= S.scope then
        S.scope, S.seen, S.received, S.node_seen, S.node_received = S.keys_scope, {}, {}, {}, {}
    end
    if S.keys_listed then
        local cur = set_of(S.watch)
        for id in pairs(S.seen) do
            if not cur[id] and not S.received[id] then
                S.received[id] = true
                S.totals.learned = S.totals.learned + 1
                emit({ t = ms(now), kind = "owned", id = id, action = "learned", reason = "ap_received" })
            end
        end
        for _, id in ipairs(S.watch) do S.seen[id] = true end
    end
    if S.node_listed then
        local cur = set_of(S.nodes)
        for id in pairs(S.node_seen) do
            if not cur[id] and not S.node_received[id] then
                S.node_received[id] = true
                S.totals.learned = S.totals.learned + 1
                emit({ t = ms(now), kind = "node_owned", id = id, action = "learned", reason = "ap_received_or_owned" })
            end
        end
        for _, id in ipairs(S.nodes) do S.node_seen[id] = true end
    end
end

local function load_keys()
    local open = S.env.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then S.keys_text = nil; keys_clear("missing"); return end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then S.keys_text = nil; keys_clear("unreadable"); return end
    if #data > KEYS_MAX_READ then S.keys_text = nil; keys_clear("too_large"); return end
    if data ~= S.keys_text then
        S.keys_text = data
        S.keys_parsed, S.keys_parse_err, S.keys_written = nil, nil, nil
        S.keys_scope, S.keys_listed = nil, false
        S.node_parsed, S.node_parse_err, S.node_listed = nil, nil, false
        local loader = S.env.json_load
        if loader == nil and type(json) == "table" then loader = json.load_file end
        if type(loader) ~= "function" then S.keys_parse_err = "json_unavailable"
        else
            local jok, doc = pcall(loader, KEYS_PATH)
            if not jok then S.keys_parse_err = "invalid_json"
            else
                S.keys_parsed, S.keys_parse_err = M.parse_keys(doc)
                S.node_parsed, S.node_parse_err = M.parse_node_keys(doc)
                if type(doc) == "table" then
                    S.keys_written = doc.written_at
                    S.keys_scope = tostring(doc.seed) .. "|" .. tostring(doc.slot)
                    local l = doc.blocked_print_weapon_ids
                    S.keys_listed = type(l) == "table" and #l > 0
                    local nl = doc.blocked_node_perk_ids
                    S.node_listed = S.node_parsed ~= nil and type(nl) == "table" and #nl > 0
                end
            end
        end
    end
    if S.keys_parsed == nil then keys_clear(S.keys_parse_err or "invalid_json"); return end
    local tf = S.env.time or os.time
    local tok, nowt = pcall(tf)
    local wa = S.keys_written
    if type(wa) ~= "number" or wa ~= wa then keys_clear("written_at_missing"); return end
    if not tok or type(nowt) ~= "number" or nowt - wa > KEYS_MAX_AGE then keys_clear("written_at_stale"); return end
    S.watch, S.keys_error = S.keys_parsed, nil
    S.nodes, S.node_keys_error = S.node_parsed or {}, S.node_parse_err
    note_received(clock())
end

-- ---------------------------------------------------------------------------
-- Install (one-shot metadata verification; no hook, no call; never retried)
-- ---------------------------------------------------------------------------
local function fail(code) error({ code = code }, 0) end

local function verify_field(utd, spec)
    local f = utd:get_field(spec.name)
    if f == nil or f:get_name() ~= spec.name or full_name(f:get_declaring_type()) ~= UNIT
            or full_name(f:get_type()) ~= "System.UInt32" or f:is_static() ~= false or f:is_literal() ~= false
            or f:get_offset_from_base() ~= spec.offset then
        fail("field_" .. spec.name)
    end
    return f
end

local function verify_find(sdk_, smtd)
    local md = smtd:get_method(FIND.sig)
    if md == nil or md:get_name() ~= FIND.name then fail("find_method") end
    local pts = md:get_param_types()
    if md:get_num_params() ~= 1 or pts == nil or full_name(pts[1]) ~= "System.UInt32"
            or full_name(md:get_return_type()) ~= UNIT or full_name(md:get_declaring_type()) ~= SM
            or md:is_static() ~= false then
        fail("find_signature")
    end
    local ok, p = pcall(function() return sdk_.to_int64(md:get_function()) end)
    if not ok or type(p) ~= "number" or p == 0 then fail("fn_nil") end
    S.code_pointer = p
    if p ~= FIND.pin then fail("fn_pin_mismatch") end
    return md
end

local function verify_unlock(wmtd)
    local md = wmtd:get_method(OWN_SIG)
    if md == nil or md:get_name() ~= "isUnlockWeapon" then fail("is_unlock_weapon_method") end
    local pts = md:get_param_types()
    if md:get_num_params() ~= 1 or pts == nil or full_name(pts[1]) ~= "System.UInt32"
            or full_name(md:get_return_type()) ~= "System.Boolean" or full_name(md:get_declaring_type()) ~= WM
            or md:is_static() ~= false then
        fail("is_unlock_weapon_signature")
    end
    return md
end

-- deps = { sdk = <sdk> }.
function M.try_install(deps)
    if not S.enabled or S.attempted then return S.state end
    S.attempted = true
    local sdk_ = type(deps) == "table" and deps.sdk or nil
    if type(sdk_) ~= "table" or type(sdk_.find_type_definition) ~= "function"
            or type(sdk_.get_managed_singleton) ~= "function" or type(sdk_.to_int64) ~= "function" then
        S.state, S.blocker = "failed", "sdk_unavailable"
        return S.state
    end
    local ok, e = pcall(function()
        local utd = sdk_.find_type_definition(UNIT)
        if full_name(utd) ~= UNIT then fail("unit_type") end
        if utd:is_value_type() ~= false then fail("unit_value_type") end   -- findUnit must return the stored object
        local fld = {}
        for _, spec in ipairs(FIELDS) do fld[spec.key] = verify_field(utd, spec) end
        local smtd = sdk_.find_type_definition(SM)
        if full_name(smtd) ~= SM then fail("manager_type") end
        local find = verify_find(sdk_, smtd)
        local wmtd = sdk_.find_type_definition(WM)
        if full_name(wmtd) ~= WM then fail("weapon_manager_type") end
        S.own_md = verify_unlock(wmtd)
        S.find, S.fld, S.sdk = find, fld, sdk_
    end)
    if ok then
        S.state, S.blocker = "armed", nil
    else
        S.state, S.find, S.fld, S.own_md = "failed", nil, nil, nil
        if type(e) == "table" and type(e.code) == "string" then S.blocker = e.code
        else S.blocker, S.last_error = "verify_error", short("install", e) end
    end
    return S.state
end

-- ---------------------------------------------------------------------------
-- Unit access (inside pcall by every caller)
-- ---------------------------------------------------------------------------
local function singleton(name)
    local o = S.sdk.get_managed_singleton(name)
    if o == nil or full_name(o:get_type_definition()) ~= name then return nil end
    return o
end

-- Returns unit, bits  |  nil, reason
local function unit_of(mgr, id)
    local u = S.find:call(mgr, id)
    if u == nil then return nil, "absent" end
    if full_name(u:get_type_definition()) ~= UNIT then return nil, "type_mismatch" end
    if uint(S.fld.hash:get_data(u)) ~= id then return nil, "hash_mismatch" end
    local bits = uint(S.fld.bits:get_data(u))
    if bits == nil then return nil, "bits_unreadable" end
    return u, bits
end

-- The only write in this module. Returns the read-back value (nil = unreadable).
local function write_bits(u, new)
    u:set_field("StateBits", new)
    return uint(S.fld.bits:get_data(u))
end

-- One pass target. lv = weapon_levels unlocked set of this snapshot. Returns action, old_bits, new_bits
local function clear_one(mgr, wm, id, lv)
    local u, bits = unit_of(mgr, id)
    if u == nil then return bits end                   -- reason string
    if not has_bit(bits, ACQUIRED) then return "clean", bits end
    if has_bit(bits, HAS_BIT) then return "has_bit", bits end  -- never touch a Has unit
    if S.owned[id] or S.received[id] then return "owned_sticky", bits end  -- owned once this boot
    if lv[id] then return "levels_unlocked", bits end                          -- PurchaseWeaponInfo._Unlock true
    local un = S.own_md:call(wm, id)
    if un == true then return "unlocked", bits end    -- AP-delivered / bought: the bit is legitimate
    if un ~= false then return "unlock_unknown", bits end
    local new = bits - ACQUIRED
    local back = write_bits(u, new)
    if back ~= new then return "write_unconfirmed", bits, back end
    return "cleared", bits, new
end

local COUNT_OF = { cleared = "cleared", unlocked = "unlocked",
                   unlock_unknown = "unlock_unknown", write_unconfirmed = "failed", error = "failed",
                   owned_sticky = "skipped_owned", levels_unlocked = "skipped_owned", has_bit = "skipped_has_bit" }

-- Restore pass: for every weapon id in blocked_print_weapon_ids (pooled, no AP receipt; the DLC weapon and, unless
-- story weapons are randomized, Shockwave Gun and Stasis Net are excluded): when StateBits has 0x80 and
-- isUnlockWeapon reads exactly false, clear only that bit and read it back. It runs only in a poll that is not
-- gameplay-qualified (a load, scene transition or sim exit), with the training-sim state known false, no runner
-- grant in flight and a fresh key file, because a 0x80 set and clear inside one mode-qualified snapshot pair would
-- park other checks of that pair. Repeating it is safe. Training-sim entry is fail-closed: WRITE_PHASES allows a
-- write only at phase 7, sim_state also reads the sim inventory sentinel, and an id read as owned in a trusted poll
-- is never cleared again this boot.
local function run_pass(now, phase, lv)
    local mgr, wm = singleton(SM), singleton(WM)
    if mgr == nil then return "no_state_manager" end
    if wm == nil then return "no_weapon_manager" end
    S.passes = S.passes + 1
    for _, id in ipairs(S.watch) do
        local ok, action, old, new = pcall(clear_one, mgr, wm, id, lv)
        if not ok then S.last_error = short("unit " .. tostring(id), action); action, old, new = "error", nil, nil end
        local k = COUNT_OF[action]
        if k ~= nil then S.totals[k] = S.totals[k] + 1 end
        -- one event per (id, action, bits) change: a repeated unlocked in every transition poll is quiet
        local tag = tostring(action) .. ":" .. tostring(old)
        if action ~= "clean" and S.last[id] ~= tag then
            emit({ t = ms(now), kind = "clear", id = id, action = action, old_bits = old, new_bits = new,
                   reason = "pooled_not_received", phase = phase })
        end
        S.last[id] = tag
    end
    return nil
end

-- Write window for the restore pass. -> true | nil, reason
local function window(snap, sim)
    local okg, g = pcall(rawget, _G, AP_GRANT_FLAG_KEY)
    if not okg or g ~= nil then return nil, "own_delivery" end
    if sim ~= false then return nil, sim == true and "in_sim" or "sim_unknown" end
    local gm = type(snap) == "table" and snap.game_mode or nil
    if type(gm) ~= "table" or gm.status ~= "ok" or gm.in_game_mode_present ~= true then
        return nil, "no_in_game_mode"
    end
    if type(gm.current_phase) ~= "number" then return nil, "phase_unknown" end
    if gm.is_in_gameplay == true and gm.current_phase == PHASE_PLAY and gm.is_playable == true then
        return nil, "in_gameplay"
    end
    if not WRITE_PHASES[gm.current_phase] then return nil, "phase_not_allowed" end  -- e.g. 3 at sim entry
    return true, "transition"
end

-- Trusted read poll for the owned set: gameplay-qualified, no mode transition requested, sim known false.
local function trusted(snap, sim)
    local gm = type(snap) == "table" and snap.game_mode or nil
    return sim == false and type(gm) == "table" and gm.status == "ok" and gm.in_game_mode_present == true
        and gm.is_in_gameplay == true and gm.current_phase == PHASE_PLAY and gm.is_playable == true
        and gm.is_mode_transition_requested == false and rawget(_G, AP_GRANT_FLAG_KEY) == nil
end

-- Sticky owned set (read only): watch ids reading weapon_levels unlocked true or isUnlockWeapon true.
local function learn(now, lv)
    if S.learn_t ~= nil and now >= S.learn_t and now - S.learn_t < LEARN_PERIOD then return end
    S.learn_t = now
    local wm = singleton(WM)
    if wm == nil then return end
    for _, id in ipairs(S.watch) do
        if not S.owned[id] then
            local src = lv[id] and "weapon_levels" or nil
            if src == nil then
                local ok, un = pcall(function() return S.own_md:call(wm, id) end)
                if ok and un == true then src = "is_unlock_weapon" end
            end
            if src ~= nil then
                S.owned[id] = true
                S.totals.learned = S.totals.learned + 1
                emit({ t = ms(now), kind = "owned", id = id, action = "learned", reason = src, phase = PHASE_PLAY })
            end
        end
    end
end

-- ---------------------------------------------------------------------------
-- Sim node restore (see header). Reads snapshot blocks only; the one write is write_bits.
-- ---------------------------------------------------------------------------
-- this poll's fresh known state_units bits of the watched nodes: id -> bits | nil, or nil (absent / stale / unknown)
local function node_units(snap)
    local su = type(snap) == "table" and snap.state_units or nil
    if type(su) ~= "table" or su.known ~= true or type(su.units) ~= "table" then return nil end
    if type(snap.sequence) ~= "number" or su.read_sequence ~= snap.sequence then return nil end
    local want, out = set_of(S.nodes), {}
    for _, u in ipairs(su.units) do
        if type(u) == "table" and want[u.hash] then out[u.hash] = uint(u.bits) end
    end
    return out
end

-- snapshot enhance_levels (PossessionPerkUnit._Unlock) -> set of perk ids reading unlocked == true (empty when unknown)
local function perks_unlocked(snap)
    local out = {}
    local el = type(snap) == "table" and snap.enhance_levels or nil
    if type(el) ~= "table" or el.known ~= true or type(el.perks) ~= "table" then return out end
    for i = 1, math.min(#el.perks, PERK_CAP) do
        local r = el.perks[i]
        if type(r) == "table" and r.unlocked == true and uint(r.perk_id) ~= nil then out[r.perk_id] = true end
    end
    return out
end

-- cur = pre plus Acquired (not in pre) plus only NODE_MASK bits (what a sim pickup may add)
local function node_residue(pre, cur)
    if uint(pre) == nil or uint(cur) == nil or cur == pre then return false end
    if has_bit(pre, ACQUIRED) or not has_bit(cur, ACQUIRED) then return false end
    if band(cur, pre) ~= pre then return false end
    return band(cur - pre, U32 - NODE_MASK) == 0
end

local NODE_COUNT = { residue = "node_residue", restored = "node_restored",
                     retired = "node_retired", dropped = "node_dropped" }

-- save / load epoch: the save observer's load count (its hook installed), or nil when unknown
local function load_epoch(snap)
    local so = type(snap) == "table" and snap.save_observer or nil
    if type(so) ~= "table" or so.enabled ~= true or so.hook_installed ~= true then return nil end
    return uint(so.load_count)
end

-- one event (and one count) per (id, action, bits) change
local function node_event(now, id, action, old, new, reason, phase)
    local tag = tostring(action) .. ":" .. tostring(old)
    if S.node_last[id] == tag then return end
    S.node_last[id] = tag
    local k = NODE_COUNT[action] or "node_skipped"
    S.totals[k] = S.totals[k] + 1
    emit({ t = ms(now), kind = "node", id = id, action = action, old_bits = old, new_bits = new, reason = reason,
           phase = phase })
end

-- Returns action, bits read
local function node_restore_one(mgr, id, rec)
    local u, bits = unit_of(mgr, id)
    if u == nil then return bits end                   -- reason string
    if bits == rec.pre then return "clean", bits end
    if not node_residue(rec.pre, bits) then return "changed", bits end    -- not a sim residue of pre: leave it
    if write_bits(u, rec.pre) ~= rec.pre then return "write_unconfirmed", bits end
    return "restored", bits
end

-- Sim nodes (NODE_SIM_VANILLA): a hacking node picked up in a training sim lands in a temporary store, but the
-- node's global unit gains 0x80. For nodes in blocked_node_perk_ids the pre-sim bits are tracked from trusted polls;
-- a sim poll showing pre plus 0x80 records a residue, and the unit is written back to pre only in the sim-exit
-- window (non-gameplay polls with the sim known false, ended by a title, gameplay, the first phase-7 poll or
-- NODE_EXIT_MAX s). A record is one-shot per sim visit and save, and dropped if the node is owned, AP-received or
-- a real pickup is seen.
local function node_poll(now, snap)
    if S.keys_error ~= nil or #S.nodes == 0 then S.node_window = "no_node_keys"; return end
    local units, unl, listed, epoch = node_units(snap), perks_unlocked(snap), set_of(S.nodes), load_epoch(snap)
    for id, rec in pairs(S.node_res) do                -- never touched: owned / received / unlisted / another save
        local why = nil
        if not listed[id] or S.node_received[id] then why = "not_blocked"
        elseif S.node_owned[id] or unl[id] then why = "unlocked"
        elseif epoch ~= nil and rec.epoch ~= epoch then why = "save_loaded" end
        if why ~= nil then
            S.node_res[id] = nil
            node_event(now, id, "dropped", nil, nil, why)
        end
    end
    if S.qual >= LEARN_STREAK then                     -- sticky owned set (trusted polls only)
        for _, id in ipairs(S.nodes) do
            if unl[id] and not S.node_owned[id] then
                S.node_owned[id] = true
                S.totals.learned = S.totals.learned + 1
                emit({ t = ms(now), kind = "node_owned", id = id, action = "learned", reason = "enhance_levels",
                       phase = PHASE_PLAY })
            end
        end
    end
    if S.sim == true then                              -- inside a sim: record residues, never write
        S.node_exit, S.node_exit_t, S.node_tb, S.node_window = true, now, {}, "in_sim"
        if units == nil then return end
        for _, id in ipairs(S.nodes) do
            local pre, cur = S.node_pre[id], units[id]
            if pre ~= nil and cur ~= nil and not S.node_owned[id] and not S.node_received[id] and not unl[id]
                    and node_residue(pre, cur) then
                local rec = S.node_res[id]
                if rec == nil then S.node_res[id] = { pre = pre, post = cur, epoch = epoch } else rec.post = cur end
                node_event(now, id, "residue", cur, S.node_res[id].pre, "in_sim")
            end
        end
        return
    end
    -- bits tracked across every fresh in-gameplay phase-20 poll (trusted or not, e.g. a first-get popup); any change
    -- away from pre there is a real pickup -> the record is retired. Reset only by non-gameplay / sim / unread polls.
    local gm = type(snap) == "table" and snap.game_mode or nil
    local playing = type(gm) == "table" and gm.status == "ok" and gm.is_in_gameplay == true
        and gm.current_phase == PHASE_PLAY
    if playing and units ~= nil then
        for _, id in ipairs(S.nodes) do
            local cur, rec = units[id], S.node_res[id]
            if cur ~= nil and rec ~= nil and S.node_tb[id] == rec.pre and cur ~= rec.pre then
                S.node_res[id] = nil                   -- a gameplay change away from pre = a real pickup: not ours
                node_event(now, id, "retired", cur, rec.pre, "gameplay_change")
            end
            S.node_tb[id] = cur
        end
    else
        S.node_tb = {}
    end
    if S.qual >= 1 then                                -- trusted gameplay poll outside a sim: the exit window closes
        S.node_exit, S.node_window, S.node_last = false, "in_gameplay", {}  -- the event log re-arms
        if units == nil then return end
        for _, id in ipairs(S.nodes) do
            local cur, rec = units[id], S.node_res[id]
            if cur ~= nil and rec ~= nil and cur == rec.pre then  -- pre confirmed: one-shot per sim visit
                S.node_res[id] = nil
                node_event(now, id, "dropped", cur, rec.pre, "pre_confirmed")
            end
            if cur ~= nil and S.qual >= LEARN_STREAK then S.node_pre[id] = cur end
        end
        return
    end
    -- the sim-exit window: non-gameplay polls with the sim known false straight after the sim; it ends at a title /
    -- phase-unknown / sim-unknown / gameplay poll, after the first phase-7 poll, or NODE_EXIT_MAX s after the last sim
    -- poll
    local _, why = window(snap, S.sim)
    local fresh_exit = S.node_exit and S.node_exit_t ~= nil and now >= S.node_exit_t
        and now - S.node_exit_t <= NODE_EXIT_MAX
    local open = fresh_exit and (why == "phase_not_allowed" or why == "transition")
    if open then
        if why == "transition" then S.node_exit = false end            -- the first phase-7 poll is the last one
        why = "sim_exit"
    elseif why ~= "own_delivery" then
        S.node_exit = false
    end
    S.node_window = why
    if not open or next(S.node_res) == nil then return end
    local mgr = singleton(SM)
    if mgr == nil then S.node_window = "no_state_manager"; return end
    local phase = snap.game_mode.current_phase
    for _, id in ipairs(S.nodes) do
        local rec = S.node_res[id]
        if rec ~= nil then
            local action, old
            if rec.epoch ~= epoch then action = "epoch_unknown"                -- the save could not be matched
            else
                local ok
                ok, action, old = pcall(node_restore_one, mgr, id, rec)
                if not ok then S.last_error = short("node " .. tostring(id), action); action, old = "error", nil end
            end
            if action == "clean" then S.node_last[id] = "clean"
            else node_event(now, id, action, old, rec.pre, why, phase) end
        end
    end
end

-- Entry frame poll (after build_snapshot). snap = this poll's snapshot.
function M.poll(snap)
    if not armed() then return S.state end
    local ok, e = pcall(function()
        local now = clock()
        if S.keys_t == nil or now < S.keys_t or now - S.keys_t >= KEYS_PERIOD then
            S.keys_t = now
            local kok, kerr = pcall(load_keys)
            if not kok then keys_clear("load_error"); S.last_error = short("keys", kerr) end
        end
        S.sim = M.sim_state(snap)
        local lv = levels_unlocked(snap)
        local tok, tr = pcall(trusted, snap, S.sim)
        S.qual = (tok and tr == true) and S.qual + 1 or 0
        if S.qual >= LEARN_STREAK and S.keys_error == nil and #S.watch > 0 then
            local lok, lerr = pcall(learn, now, lv)
            if not lok then S.last_error = short("learn", lerr) end
        end
        local nok, nerr = pcall(node_poll, now, snap)
        if not nok then S.last_error = short("node", nerr) end
        local open, why = window(snap, S.sim)
        S.window = why
        if not open then return end
        if S.keys_error ~= nil or #S.watch == 0 then S.window = "transition_no_keys"; return end
        local gm = snap.game_mode
        local err = run_pass(now, gm.current_phase, lv)
        if err ~= nil then S.window = err end
    end)
    if not ok then S.last_error = short("poll", e) end
    return S.state
end

-- Rack / drop rule ownership (weapon_pickup_observer via package.loaded; plain table reads, no game call):
-- true = owned this boot (sticky isUnlockWeapon / weapon_levels read, or AP-received); nil = no knowledge, never false.
function M.owned(id)
    if not armed() then return nil end
    if S.owned[id] or S.received[id] then return true end
    return nil
end

-- ---------------------------------------------------------------------------
-- Exact restore API (stamp_gate.lua; called inside its hooks, each body under pcall here)
-- ---------------------------------------------------------------------------
-- Current StateBits of unit `id`, or nil (not armed / unreadable).
function M.unit_bits(id)
    if not armed() then return nil end
    local ok, bits = pcall(function()
        local mgr = singleton(SM)
        if mgr == nil then return nil end
        local u, b = unit_of(mgr, id)
        if u == nil then return nil end
        return b
    end)
    if ok then return bits end
    return nil
end

-- Exact restore for stamp_gate: unit_bits(id) is read before a skipped bingo weapon grant and restore_exact writes it
-- back in the same purchase call's POST, only when the current bits are pre plus bits inside RESTORE_MASK (0x85).
-- Returns an action string.
function M.restore_exact(id, pre, reason)
    local now = clock()
    local action, cur = "unavailable", nil
    if armed() and uint(id) ~= nil and uint(pre) ~= nil then
        local ok, a, c = pcall(function()
            local mgr = singleton(SM)
            if mgr == nil then return "no_state_manager" end
            local u, bits = unit_of(mgr, id)
            if u == nil then return bits end
            if bits == pre then return "unchanged", bits end
            if band(bits, pre) ~= pre then return "not_superset", bits end   -- the game cleared a bit: leave it
            if band(bits - pre, U32 - RESTORE_MASK) ~= 0 then return "unexpected_bits", bits end
            if write_bits(u, pre) ~= pre then return "write_unconfirmed", bits end
            return "restored", bits
        end)
        if ok then action, cur = a, c else action = "error"; S.last_error = short("restore " .. tostring(id), a) end
    end
    if action == "restored" then S.totals[action] = S.totals[action] + 1
    elseif action ~= "unchanged" then S.totals.restore_skipped = S.totals.restore_skipped + 1 end
    emit({ t = ms(now), kind = "restore", id = id, action = action, old_bits = cur, new_bits = pre,
           reason = type(reason) == "string" and string.sub(reason, 1, 64) or nil })
    return action
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block(boot_id)
    if not S.enabled then return nil end
    local events, watch, excl, owned, recv = {}, {}, {}, {}, {}
    local nodes, nowned, nrecv, nres = {}, {}, {}, {}
    for i, ev in ipairs(S.ring) do events[i] = ev end
    for i, w in ipairs(S.watch) do watch[i] = w end
    for w in pairs(S.excluded) do excl[#excl + 1] = w end
    for w in pairs(S.owned) do owned[#owned + 1] = w end
    for w in pairs(S.received) do recv[#recv + 1] = w end
    for i, w in ipairs(S.nodes) do nodes[i] = w end
    for w in pairs(S.node_owned) do nowned[#nowned + 1] = w end
    for w in pairs(S.node_received) do nrecv[#nrecv + 1] = w end
    for w, r in pairs(S.node_res) do
        nres[#nres + 1] = { id = w, pre = r.pre, post = r.post, __order = { "id", "pre", "post" } }
    end
    table.sort(excl); table.sort(owned); table.sort(recv); table.sort(nowned); table.sort(nrecv)
    table.sort(nres, function(a, b) return a.id < b.id end)
    local totals = { __order = TOTALS }
    for _, k in ipairs(TOTALS) do totals[k] = S.totals[k] end
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, state = S.state,
             blocker = S.blocker, boot_id = type(boot_id) == "string" and boot_id or nil, code_pointer = S.code_pointer,
             sim = S.sim, window = S.window, keys_error = S.keys_error, watch = watch, excluded = excl, owned = owned,
             received = recv, node_keys_error = S.node_keys_error, nodes = nodes,
             node_owned = nowned, node_received = nrecv, node_residue = nres, node_exit = S.node_exit,
             node_window = S.node_window, passes = S.passes, totals = totals, last_error = S.last_error,
             next_seq = S.seq, truncated = S.truncated, events = events }
end

M._internals = {
    SCHEMA = SCHEMA, KEYS_PATH = KEYS_PATH, FIND = FIND, FIELDS = FIELDS, ACQUIRED = ACQUIRED,
    RESTORE_MASK = RESTORE_MASK, SIM_SUB_MODE = SIM_SUB_MODE, ALWAYS_EXCLUDED = ALWAYS_EXCLUDED,
    STORY_WEAPON_IDS = STORY_WEAPON_IDS, band = band, WRITE_PHASES = WRITE_PHASES, SIM_SENTINEL = SIM_SENTINEL,
    NODE_MASK = NODE_MASK, node_residue = node_residue,
    env = function(e) S.env = type(e) == "table" and e or {} end,
}

return M
