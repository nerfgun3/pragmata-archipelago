-- pragmata_ap.stamp_gate: optional Stamp Club reward gate (cell purchases and bingo tiers). Off by default. In
-- suppress mode a bought cell or reached bingo tier gives only its AP item: the vanilla inner grant is skipped inside
-- the app.gui.ui5132.purchase(uint) call, while the purchase itself (payment, the Unit(id) 0x01 check bit, notices,
-- UI) runs.
-- Called by the entry poll. Reads the runner's suppress_keys.json (the pool and shuffled id lists, stamp_shop_ids); a
-- missing, stale or invalid file skips nothing. Writes observer.json block stamp_gate (schema pragmata.stamp_gate/1).
-- Safety: any unverified method, code pointer or hook storage means no hook ("unverified"); a Lua error in a hook
-- faults the module and the hooks stay pass-through. Story items, unshuffled key items, outfits and our own
-- deliveries are never skipped. Plain data only; no managed object is kept.

local M = {}

local SCHEMA        = "pragmata.stamp_gate/1"
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_PERIOD   = 1.0  -- s between key-file reads (same as reward_gate / printer_gate)
local KEYS_MAX_READ = 1048576    -- bytes; larger = invalid
local KEYS_MAX_AGE  = 300        -- s; written_at missing/older = runner gone = nothing skipped
local KEYS_CAP      = 4096       -- entries read per list
local WINDOW_MAX    = 0.5  -- s; an older window has expired and never skips (same as reward_gate)
local RING_CAP      = 64
local MAX_ERR       = 120
local TWO32         = 4294967296
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"   -- session runner re-entrancy marker
local INNER_KEY     = "pragmata_stamp_gate_inner"                  -- hook-storage key (inner call let run)
local ACTION_UNLOCK = 0x51A97B3C  -- the reinforce Unlock action ui5132.purchase passes (1370061628)
local MOD_FAMILY, NODE_FAMILY = 629542793, 2943986455

-- Hook specs: expected signatures and code pins for the supported game build.
local SPECS = {
    window = { type = "app.gui.ui5132", sig = "purchase(System.UInt32)", name = "purchase",
               params = { "^System%.UInt32$" }, ret = "^System%.Boolean$", declaring = "^app%.gui%.ui5132$",
               pin = 0x145651F50, method = "app.gui.ui5132.purchase" },
    item_main = { type = "app.InventoryManager", name = "acquireItemMain",
                  sig = "acquireItemMain(app.AcquisitionItemInfo, app.InventoryManager.AcquireItemOptions)",
                  params = { "^app%.AcquisitionItemInfo$", "^app%.InventoryManager[%./]AcquireItemOptions$" },
                  declaring = "^app%.InventoryManager$", pin = 0x140830B10,
                  method = "app.InventoryManager.acquireItemMain" },
    rm_purchase = { type = "app.ReinforceManager", name = "purchase",
                    sig = "purchase(System.UInt32, System.UInt32, System.Boolean)",
                    params = { "^System%.UInt32$", "^System%.UInt32$", "^System%.Boolean$" }, ret = "^System%.Boolean$",
                    declaring = "^app%.ReinforceManager$", pin = 0x1453FE920,
                    method = "app.ReinforceManager.purchase" },
}

-- Stamp shop ids (66 cell shop_item_id + 15 bingo tier reward_item_id = the tier's shop item id). A window for any
-- other id never skips.
local CELL_IDS = { 200705387, 219388818, 333122050, 356051457, 366073468, 381684974, 557148559, 576830109, 613927672,
    721719092, 866628003, 897453041, 903493621, 965086498, 968151339, 971153301, 979991955, 986598622, 1039425231,
    1176481911, 1221217244, 1239936030, 1297405371, 1469547792, 1482617651, 1490041168, 1496223635, 1564015563,
    1685615129, 1695047997, 1798192645, 1858989822, 1880317575, 2017460878, 2041117096, 2125415721, 2139373739,
    2263433746, 2362492429, 2481250673, 2722397831, 2725083881, 2819452367, 2844172236, 2849766164, 2884830879,
    2900974600, 2932755518, 2944706308, 2972313164, 3082748217, 3218651586, 3272249625, 3307769399, 3409470610,
    3435362708, 3648932492, 3736728228, 3845344863, 3850366568, 3868049696, 3874593843, 4092418926, 4174632782,
    4209966062, 4274713338 }
local TIER_IDS = { 2186558575, 1154240407, 3089057011, 3885236782, 4163032209, 3348214148, 300317150, 2846760165,
    3018886873, 2540123991, 4231409943, 4288506889, 4119417385, 1366827453, 3696928684 }
-- Outfit (costume) ids: never suppressed. The 12 Stamp Club outfits (cells B0 c8, B1 c14, B2 c3, B2 c6,
-- B4 c0, B4 c5; Blackouts B0-B4; B4 tier-0) + every other costume id.
local OUTFIT_IDS = { 197104135, 417316396, 528609883, 636998465, 651387388, 786712773, 796234850, 972751114, 986927940,
    1094426585, 1111306977, 1153213744, 1341556643, 1702177636, 2031087275, 2174125206, 2204596778, 2339518811,
    2422995780, 2488109035, 2692623705, 2983268290, 3369865997, 3546375056, 4030313727, 4041421592, 4178036051,
    4213906486, 4275720099 }
-- Same as reward_gate.lua STORY_ITEM_IDS / STORY_PERK_IDS / KEY_ITEM_IDS (tests/test_stamp_gate.py keeps them in sync).
local STORY_ITEM_IDS = { 594303752, 1363364141, 725482672, 3530230425,
                         1802091743, 3549133694, 1764290202, 37185847, 3018310814, 1449550544 }
local STORY_PERK_IDS = { 3553535700, 4251594225, 3372994762, 1908363473, 2481915581 }
local KEY_ITEM_IDS = { 2429803748, 410847773, 1786547206, 772735750,
                       2817286685, 2716541145, 1591402201, 3929263919, 3084090558, 60698712, 1123299822,
                       1966150077, 1951767408, 546576816, 3440652198, 3970737334, 1650242729, 3136906403, 1010019990,
                       1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365 }
-- Currencies: Lunafilament (bingo line filament, granted outside the window anyway) and Cabin Coin (the payment).
local CURRENCY_IDS = { 2227368435, 701076331 }
local function set_of(l) local s = {} for _, v in ipairs(l) do s[v] = true end return s end
local CELL, TIER, OUTFIT = set_of(CELL_IDS), set_of(TIER_IDS), set_of(OUTFIT_IDS)
local STORY, STORY_PERK, KEY_ITEM, CURRENCY = set_of(STORY_ITEM_IDS), set_of(STORY_PERK_IDS), set_of(KEY_ITEM_IDS),
                                              set_of(CURRENCY_IDS)

local COUNTERS = { "windows", "windows_unknown", "window_expired", "skipped", "vanilla_not_shuffled",
                   "vanilla_no_keys", "refused", "outfit_refused", "nested", "own_delivery", "unreadable",
                   "shape_mismatch", "no_storage", "not_in_slot", "no_grant_call" }
local EVENT_ORDER = { "seq", "t", "kind", "shop_id", "method", "item_id", "perk_id", "family", "qty", "decision",
                      "reason", "n" }
local BLOCK_ORDER = { "schema", "enabled", "state", "blocker", "boot_id", "hooks", "unresolved",
                      "keys_error", "keys_loaded", "keys_refused", "counters", "last_error", "next_seq", "events" }
local LOADED_ORDER = { "items", "perks", "mods", "slot" }

-- ---------------------------------------------------------------------------
-- State (plain data only)
-- ---------------------------------------------------------------------------
local S = { enabled = false, state = "off", blocker = nil, attempted = false, sdk = nil,
            thread = nil, call_original = nil, skip_original = nil, hooks = {}, unresolved = {}, last_error = nil,
            env = {} }
local C = {}
for _, n in ipairs(COUNTERS) do C[n] = 0 end
local W = nil                                          -- { t, shop, kind, depth, inner, calls, poisoned } | nil
local _ring, _count, _seq = {}, 0, 0
local _keys, _keys_error = nil, "not_loaded"    -- { items, perks, mods = {id=true}, slot = {id=true}|nil, n, refused }
local _keys_text, _keys_parsed, _keys_parse_err, _keys_written, _keys_t = nil, nil, nil, nil, nil
local _keys_logged = nil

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
    if v >= -2147483648 and v < 0 then return v + TWO32 end   -- sign-extended uint read
    return nil
end

local function i32(v)
    v = int(v)
    if v == nil then return nil end
    if v >= -2147483648 and v < 2147483648 then return v end
    if v >= 2147483648 and v <= TWO32 - 1 then return v - TWO32 end
    return nil
end

local full_name = util.full_name

local field = util.field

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

local function active() return S.state == "armed" end

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
-- opts = { enabled } (strict boolean).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    if not S.enabled then S.state, S.blocker = "off", nil
    elseif not S.attempted then S.state, S.blocker = "unverified", "pending_install" end
    return S.enabled
end

function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

-- ---------------------------------------------------------------------------
-- Key file (M.poll from the entry's frame-driven poll; never inside a hook)
-- ---------------------------------------------------------------------------
-- doc (decoded JSON table) -> { items, perks, mods, n, refused }, or nil + error string.
function M.parse_keys(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local out = { items = {}, perks = {}, mods = {}, n = { items = 0, perks = 0, mods = 0 }, refused = 0 }
    for _, pair in ipairs({ { "shuffled_item_ids", "items" }, { "pool_perk_ids", "perks" },
                            { "pool_mod_perk_ids", "mods" } }) do
        local l = doc[pair[1]]
        if l == nil then l = {} end                     -- older runner: that kind stays vanilla
        if type(l) ~= "table" then return nil, "bad_" .. pair[1] end
        local set, k = out[pair[2]], pair[2]
        for i = 1, math.min(#l, KEYS_CAP) do
            local id = u32(l[i])
            if id ~= nil and id ~= 0 and not set[id] then
                if STORY[id] or STORY_PERK[id] or OUTFIT[id] or CURRENCY[id]
                        or (k == "items" and (id == MOD_FAMILY or id == NODE_FAMILY)) then
                    out.refused = out.refused + 1           -- never suppressed / a family hash alone never matches
                else
                    set[id] = true
                    out.n[k] = out.n[k] + 1
                end
            end
        end
    end
    -- the slot's Stamp Club locations (shop ids); absent = older runner (every known stamp window may skip)
    local sl = doc.stamp_shop_ids
    if sl ~= nil then
        if type(sl) ~= "table" then return nil, "bad_stamp_shop_ids" end
        out.slot, out.n.slot = {}, 0
        for i = 1, math.min(#sl, KEYS_CAP) do
            local id = u32(sl[i])
            if id ~= nil and (CELL[id] or TIER[id]) then
                if not out.slot[id] then out.slot[id] = true; out.n.slot = out.n.slot + 1 end
            elseif id ~= nil then
                out.refused = out.refused + 1               -- not a stamp shop id: can never open a window
            end
        end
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
    local tag = _keys ~= nil and ("loaded:" .. _keys.n.items .. ":" .. _keys.n.perks .. ":" .. _keys.n.mods .. ":"
                                  .. tostring(_keys.n.slot))
                or tostring(_keys_error)
    if tag ~= _keys_logged then                         -- key-file state change -> one event
        _keys_logged = tag
        emit({ t = ms(now), kind = "keys", reason = _keys ~= nil and "loaded" or _keys_error,
               n = _keys ~= nil and (_keys.n.items + _keys.n.perks + _keys.n.mods) or 0 })
    end
end

-- ---------------------------------------------------------------------------
-- Window (ui5132.purchase PRE opens, POST closes; expiry + depth guard a lost POST)
-- ---------------------------------------------------------------------------
local function live_window(now)
    local w = W
    if w == nil then return nil end
    if now < w.t or now - w.t > WINDOW_MAX then
        W = nil
        C.window_expired = C.window_expired + 1
        emit({ t = ms(now), kind = w.kind, shop_id = w.shop, decision = "vanilla", reason = "window_expired" })
        return nil
    end
    return w
end

-- How the game purchases: ui5132.purchase(uint id) is called from onHoldCompleted (cell) and checkBingo (tier). It
-- pays, sets Unit(id) |= 1, then for each reward id calls ReinforceManager.purchase(rid, 0x51A97B3C, true) for weapon
-- and node entries or InventoryManager.acquireItemMain otherwise (Item category 0xFD8A79F7, Perk category
-- 0xD0173FE3). Figures, shop logs and outfits make no grant call (unit bits only), so they stay vanilla. purchase
-- PRE opens the window {shop id, cell or bingo,
-- depth, t} and POST closes it (expiry WINDOW_MAX); a window that closes with no inner grant call emits no_grant_call
-- (or not_purchased when purchase returned false).
local function window_pre(args)
    local now = clock()
    local w = live_window(now)
    if w ~= nil then w.depth = w.depth + 1; return end   -- re-entrant purchase: same window
    C.windows = C.windows + 1
    local shop = prim(args[3])
    local kind = (shop ~= nil and CELL[shop] and "cell") or (shop ~= nil and TIER[shop] and "bingo") or "unknown"
    if kind == "unknown" then C.windows_unknown = C.windows_unknown + 1 end
    W = { t = now, shop = shop, kind = kind, depth = 1, inner = 0, calls = 0, poisoned = false }
    emit({ t = ms(now), kind = "window", shop_id = shop, reason = kind })
end

-- A skipped weapon reward still gets its own unit bits set by purchase after the inner call (Unit(rid) |= 0x80 +
-- |= 0x05, e.g. a skipped Drone Hive ends at 0x85). Its pre-call bits are read at the skip and written back in the
-- outermost window POST (same frame) by pragmata_ap/weapon_state_guard.lua, only when the entry loaded and armed it
-- (flag WEAPON_STATE_GUARD_ENABLED; package.loaded lookup only, never a file load inside a hook). No guard or
-- unreadable bits: nothing is restored and one event is emitted.
local function guard_mod()
    local g = package.loaded["pragmata_ap.weapon_state_guard"]
    if type(g) == "table" and type(g.unit_bits) == "function" and type(g.restore_exact) == "function" then return g end
    return nil
end

local function note_weapon_skip(w, id, now)
    local g, pre = guard_mod(), nil
    if g == nil then return end  -- guard not loaded (flag off): no restore, no event
    if id ~= nil then
        local ok, b = pcall(g.unit_bits, id)
        if ok then pre = b end
    end
    if pre == nil then
        emit({ t = ms(now), kind = "unit_restore", shop_id = w.shop, item_id = id, decision = "vanilla",
               reason = "restore_unavailable" })
        return
    end
    w.restore = w.restore or {}
    w.restore[#w.restore + 1] = { id = id, pre = pre }
end

local function restore_weapons(w)
    local g = guard_mod()
    for _, r in ipairs(w.restore) do
        local action = "unavailable"
        if g ~= nil then
            local ok, a = pcall(g.restore_exact, r.id, r.pre, "bingo:" .. tostring(w.shop))
            action = ok and tostring(a) or "error"
        end
        emit({ t = ms(clock()), kind = "unit_restore", shop_id = w.shop, item_id = r.id, decision = action,
               reason = "skipped_weapon_reward", n = r.pre })
    end
end

-- retval: purchase(uint) -> bool (low byte; nil when unreadable)
local function window_post(retval)
    local w = W
    if w == nil then return end
    w.depth = w.depth - 1
    if w.depth > 0 then return end
    W = nil
    if w.restore ~= nil then restore_weapons(w) end
    if w.calls == 0 then                                 -- no inner grant call: unit-bit-only reward / not purchased
        local rv = prim(retval)
        C.no_grant_call = C.no_grant_call + 1
        emit({ t = ms(clock()), kind = w.kind, shop_id = w.shop, decision = "vanilla",
               reason = (rv ~= nil and rv % 256 == 0) and "not_purchased" or "no_grant_call" })
    end
end

local function storage()
    local ok, st = pcall(S.thread.get_hook_storage)
    if ok and type(st) == "table" then return st end
    return nil
end

-- ---------------------------------------------------------------------------
-- Inner-grant decisions (run inside the hook wrapper's pcall)
-- ---------------------------------------------------------------------------
local function refuse(id)
    if id == nil then return nil end
    if STORY[id] or STORY_PERK[id] then return "story_critical" end
    if OUTFIT[id] then return "outfit" end
    if CURRENCY[id] then return "currency" end
    if KEY_ITEM[id] and not (_keys ~= nil and _keys.items[id]) then return "key_item_not_shuffled" end
    return nil
end

-- Returns true = skip. Emits one event per decision.
local function decide(w, method, now, r)
    local e = { t = ms(now), kind = w.kind, shop_id = w.shop, method = method, item_id = r.id, perk_id = r.perk,
                family = r.family, qty = r.qty }
    if r.reason ~= nil then
        e.decision, e.reason = "vanilla", r.reason
        emit(e)
        return false
    end
    C.skipped = C.skipped + 1
    e.decision, e.reason = "skipped", r.match
    emit(e)
    return true
end

local function refused(r, why)
    -- refused = story / unshuffled key item / currency
    if why == "outfit" then C.outfit_refused = C.outfit_refused + 1 else C.refused = C.refused + 1 end
    r.reason = why
    return r
end

-- acquireItemMain(AcquisitionItemInfo, AcquireItemOptions): args[3] = the info (read here only).
-- The inner PRE returns SKIP_ORIGINAL only inside an open window of a known shop id, for a first-level call, and not
-- while the runner's own-delivery marker is set. acquireItemMain must carry a _PerkInfo._PerkID in
-- pool_mod_perk_ids or pool_perk_ids, or a weapon or item id (qty > 0) in shuffled_item_ids; the family hashes
-- 629542793 and 2943986455 alone never match. ReinforceManager.purchase must use action 0x51A97B3C with the free
-- flag set and an id in those lists. When the key file lists stamp_shop_ids, a window whose shop id is not listed
-- never skips (reason not_in_slot); an absent field lets any known stamp window skip.
local function judge_item(args)
    local r = {}
    local info = S.sdk.to_managed_object(args[3])
    if info == nil then C.unreadable = C.unreadable + 1; r.reason = "item_unreadable"; return r end
    local q = field(info, "_ItemQuantityInfo")
    r.id, r.qty = u32(field(q, "_ID")), i32(field(q, "_Quantity"))
    local perk, weapon = field(info, "_PerkInfo"), field(info, "_WeaponInfo")
    local keys = _keys
    if perk ~= nil then  -- mod / node / ability (the 0xD0173FE3 mod branch)
        r.perk, r.family = u32(field(perk, "_PerkID")), u32(field(perk, "_ItemID"))
        if r.perk == nil or r.perk == 0 then C.unreadable = C.unreadable + 1; r.reason = "perk_unreadable"; return r end
        local why = refuse(r.perk) or refuse(r.family ~= MOD_FAMILY and r.family ~= NODE_FAMILY and r.family or nil)
        if why ~= nil then return refused(r, why) end
        if keys.mods[r.perk] then r.match = "pool_mod_perk"
        elseif keys.perks[r.perk] then r.match = "pool_perk"
        else C.vanilla_not_shuffled = C.vanilla_not_shuffled + 1; r.reason = "not_shuffled" end
        return r
    end
    if weapon ~= nil then  -- weapon reward: weapon id = item hash
        local wid = u32(field(weapon, "_ID")) or r.id
        r.id = wid
        if wid == nil or wid == 0 then C.unreadable = C.unreadable + 1; r.reason = "weapon_unreadable"; return r end
        local why = refuse(wid)
        if why ~= nil then return refused(r, why) end
        if keys.items[wid] then r.match = "shuffled_weapon"
        else C.vanilla_not_shuffled = C.vanilla_not_shuffled + 1; r.reason = "not_shuffled" end
        return r
    end
    if r.id == nil or r.qty == nil then C.unreadable = C.unreadable + 1; r.reason = "item_unreadable"; return r end
    if r.id == 0 or r.qty <= 0 then C.shape_mismatch = C.shape_mismatch + 1; r.reason = "no_quantity"; return r end
    local why = refuse(r.id)
    if why ~= nil then return refused(r, why) end
    if keys.items[r.id] then r.match = "shuffled_item"
    else C.vanilla_not_shuffled = C.vanilla_not_shuffled + 1; r.reason = "not_shuffled" end
    return r
end

-- ReinforceManager.purchase(uint id, uint action, bool free): args[3..5] (low 32 bits / low byte).
local function judge_rm(args)
    local r = {}
    local id, action, free = prim(args[3]), prim(args[4]), prim(args[5])
    r.perk = id
    if id == nil or action == nil or free == nil then
        C.unreadable = C.unreadable + 1; r.reason = "args_unreadable"; return r
    end
    if action ~= ACTION_UNLOCK or free % 256 == 0 then  -- the stamp path passes (rid, Unlock, true)
        C.shape_mismatch = C.shape_mismatch + 1; r.reason = "shape_mismatch"; return r
    end
    local why = refuse(id)
    if why ~= nil then return refused(r, why) end
    local keys = _keys
    if keys.perks[id] then r.match = "pool_perk"
    elseif keys.mods[id] then r.match = "pool_mod_perk"
    elseif keys.items[id] then r.match = "shuffled_weapon"
    else C.vanilla_not_shuffled = C.vanilla_not_shuffled + 1; r.reason = "not_shuffled" end
    return r
end

-- Shared inner PRE body. Returns true = return SKIP_ORIGINAL.
local function inner_body(judge, method, args)
    local now = clock()
    local w = live_window(now)
    if w == nil then return false end
    w.calls = w.calls + 1
    local st = storage()
    if st ~= nil then st[INNER_KEY] = nil end            -- this invocation decides afresh
    local function let_run()                            -- the original runs: grants nested in it stay vanilla
        if st ~= nil then st[INNER_KEY] = true; w.inner = w.inner + 1 else w.poisoned = true end
        return false
    end
    if st == nil then C.no_storage = C.no_storage + 1 end
    if w.inner > 0 then
        C.nested = C.nested + 1
        emit({ t = ms(now), kind = w.kind, shop_id = w.shop, method = method, decision = "vanilla", reason = "nested" })
        return let_run()
    end
    local r
    if w.poisoned or st == nil then r = { reason = "no_storage" }
    elseif w.kind == "unknown" then r = { reason = "shop_id_unknown" }
    elseif own_delivery() then C.own_delivery = C.own_delivery + 1; r = { reason = "own_delivery" }
    elseif _keys == nil then C.vanilla_no_keys = C.vanilla_no_keys + 1; r = { reason = "no_keys" }
    elseif _keys.slot ~= nil and not _keys.slot[w.shop] then
        C.not_in_slot = C.not_in_slot + 1; r = { reason = "not_in_slot" }
    else r = judge(args) end
    local hit = decide(w, method, now, r)
    if hit and S.state == "armed" then                   -- skipped: nothing nested runs, POST has nothing to undo
        if r.match == "shuffled_weapon" then note_weapon_skip(w, r.id or r.perk, now) end  -- unit-bit restore
        return true
    end
    return let_run()
end

local function make_inner_pre(judge, method)
    return function(args)
        if W == nil or not active() then return S.call_original end   -- fast path: no stamp window
        local ok, v = pcall(inner_body, judge, method, args)
        if not ok then fault("inner_pre_error", v); return S.call_original end
        if v == true and S.state == "armed" then return S.skip_original end
        return S.call_original
    end
end

local function inner_post(retval)
    if W ~= nil and active() then
        local ok, err = pcall(function()
            local st = storage()
            if st ~= nil and st[INNER_KEY] then
                st[INNER_KEY] = nil
                if W ~= nil and W.inner > 0 then W.inner = W.inner - 1 end
            end
        end)
        if not ok then fault("inner_post_error", err) end
    end
    return retval
end

local function window_hook_pre(args)
    if active() then
        local ok, err = pcall(window_pre, args)
        if not ok then fault("window_pre_error", err) end
    end
    return S.call_original
end

local function window_hook_post(retval)
    if active() then
        local ok, err = pcall(window_post, retval)
        if not ok then fault("window_post_error", err) end
    end
    return retval
end

-- ---------------------------------------------------------------------------
-- Install (one-shot, never retried; from the entry's world-loaded poll)
-- ---------------------------------------------------------------------------
-- Returns method definition, or nil + reason. Exact signature first, then by name; then every check must pass.
local function resolve(sdk_, spec)
    local tok, td = pcall(sdk_.find_type_definition, spec.type)
    if not tok or td == nil then return nil, "type_unresolved" end
    local md = nil
    local ok1, m1 = pcall(function() return td:get_method(spec.sig) end)
    if ok1 then md = m1 end
    if md == nil then
        local ok2, m2 = pcall(function() return td:get_method(spec.name) end)
        if ok2 then md = m2 end
    end
    if md == nil then return nil, "unresolved" end
    local ok, why = pcall(function()
        if md:is_static() ~= false then return "static" end
        if md:get_num_params() ~= #spec.params then return "arity" end
        local pts = md:get_param_types()
        for i, want in ipairs(spec.params) do
            local n = full_name(pts and pts[i])
            if n == nil or string.find(n, want) == nil then return "param" .. i end
        end
        if spec.ret ~= nil then
            local rn = full_name(md:get_return_type())
            if rn == nil or string.find(rn, spec.ret) == nil then return "return_type" end
        end
        local dn = full_name(md:get_declaring_type())
        if dn == nil or string.find(dn, spec.declaring) == nil then return "declaring_type" end
        local a = int(sdk_.to_int64(md:get_function()))
        if a ~= spec.pin then return "code_pointer" end
        return nil
    end)
    if not ok then return nil, "verify_error" end
    if why ~= nil then return nil, why end
    return md, nil
end

-- deps = { sdk, thread }.
function M.try_install(deps)
    if not S.enabled or S.attempted then return M.status() end
    S.attempted = true
    local function no(why, what)
        S.state, S.blocker = "unverified", why
        if what ~= nil then S.unresolved[#S.unresolved + 1] = what end
        emit({ t = ms(clock()), kind = "install", reason = why })
    end
    local ok, err = pcall(function()
        local sdk_ = type(deps) == "table" and deps.sdk or nil
        local th = type(deps) == "table" and deps.thread or nil
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_int64) ~= "function"
                or type(sdk_.to_managed_object) ~= "function" or type(sdk_.find_type_definition) ~= "function"
                or type(sdk_.PreHookResult) ~= "table" or sdk_.PreHookResult.CALL_ORIGINAL == nil then
            return no("sdk_unavailable")
        end
        if sdk_.PreHookResult.SKIP_ORIGINAL == nil then return no("skip_original_unavailable") end
        if type(th) ~= "table" or type(th.get_hook_storage) ~= "function" then return no("hook_storage_unavailable") end
        S.sdk, S.thread = sdk_, th
        S.call_original, S.skip_original = sdk_.PreHookResult.CALL_ORIGINAL, sdk_.PreHookResult.SKIP_ORIGINAL
        local mds = {}
        for _, k in ipairs({ "window", "item_main", "rm_purchase" }) do
            local md, why = resolve(sdk_, SPECS[k])
            if md == nil then return no(k .. "_" .. tostring(why), SPECS[k].method) end
            mds[k] = md
        end
        -- the window hook goes in first; the inner hooks only if it did (they act only inside a window)
        if not pcall(sdk_.hook, mds.window, window_hook_pre, window_hook_post) then
            return no("hook_failed", SPECS.window.method)
        end
        S.hooks[#S.hooks + 1] = SPECS.window.method
        local inner = { { "item_main", judge_item, "acquireItemMain" },
                        { "rm_purchase", judge_rm, "ReinforceManager.purchase" } }
        for _, h in ipairs(inner) do
            if not pcall(sdk_.hook, mds[h[1]], make_inner_pre(h[2], h[3]), inner_post) then
                return no("hook_failed", SPECS[h[1]].method)
            end
            S.hooks[#S.hooks + 1] = SPECS[h[1]].method
        end
        S.state, S.blocker = "armed", nil
        emit({ t = ms(clock()), kind = "install", reason = S.state })
    end)
    if not ok then
        S.state, S.blocker = "unverified", "install_error"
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
    local loaded = { __order = LOADED_ORDER, items = 0, perks = 0, mods = 0 }   -- slot: nil = field absent
    if _keys ~= nil then
        loaded.items, loaded.perks, loaded.mods, loaded.slot = _keys.n.items, _keys.n.perks, _keys.n.mods, _keys.n.slot
    end
    local hooks, unresolved = {}, {}
    for i, v in ipairs(S.hooks) do hooks[i] = v end
    for i, v in ipairs(S.unresolved) do unresolved[i] = v end
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, state = S.state,
             blocker = S.blocker, boot_id = type(boot_id) == "string" and boot_id or nil, hooks = hooks,
             unresolved = unresolved, keys_error = _keys_error, keys_loaded = loaded,
             keys_refused = _keys ~= nil and _keys.refused or 0, counters = counters, last_error = S.last_error,
             next_seq = _seq, events = events }
end

function M.status()
    return { enabled = S.enabled, state = S.state, blocker = S.blocker, attempted = S.attempted,
             keys_error = _keys_error, last_error = S.last_error }
end

M._internals = {
    SCHEMA = SCHEMA, KEYS_PATH = KEYS_PATH, SPECS = SPECS, CELL_IDS = CELL_IDS, TIER_IDS = TIER_IDS,
    OUTFIT_IDS = OUTFIT_IDS, STORY_ITEM_IDS = STORY_ITEM_IDS, STORY_PERK_IDS = STORY_PERK_IDS,
    KEY_ITEM_IDS = KEY_ITEM_IDS, ACTION_UNLOCK = ACTION_UNLOCK, WINDOW_MAX = WINDOW_MAX, KEYS_MAX_AGE = KEYS_MAX_AGE,
    window = function() return W end,
    env = function(e) S.env = type(e) == "table" and e or {} end,
}

return M
