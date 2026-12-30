-- pragmata_ap.red_gate_sync: keeps the generic Red Gate Key (2429803748) in step with the per-gate keys the player
-- owns. Off unless the entry flag RED_GATE_SYNC_ENABLED is set; loading performs no SDK call. Every Red Gate consumes
-- that one generic key, but AP has one key per gate, so this module gives or removes the generic key through two
-- inventory calls (acquireInventoryItemMain, useInventoryItem) and vetoes a gate whose key the player does not own.
-- Reads the runner block red_gate_sync in suppress_keys.json (absent, stale or malformed = idle) and the gate units
-- from StateManager. Writes observer.json block red_gate_sync (schema pragmata.red_gate_sync_status/1).
-- Safety: only that one item id is touched; no StateManager or field write, no call on the gate prop, no
-- SKIP_ORIGINAL, no per-frame work. Every PRE returns CALL_ORIGINAL; every POST returns retval unchanged except the
-- one vetoed getItemQuantity. Install is a one-shot metadata check (signatures, declaring types, code pins).

local M = {}

local SCHEMA        = "pragmata.red_gate_sync_status/1"
local BLOCK_SCHEMA  = "pragmata.red_gate_sync/1"          -- runner input block
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_MAX_READ = 1048576    -- bytes
local KEYS_MAX_AGE  = 300        -- s; written_at missing / older = runner gone = idle (same as weapon_state_guard)
local KEY_ID        = 2429803748 -- the generic Red Gate Key (catalog key_item 2429803748); the only item touched
local SPENT_BIT     = 0x2        -- gate unit bit: key spent / gate opened
local GATE_PREFIX   = "sm70_029" -- Red Gate prop (owner of the consuming InspectAreaTrigger)
local POLL_PERIOD   = 1.0        -- s between work ticks
local SETTLE_S      = 3.0        -- s of continuous stable gameplay + valid block before any call
local TRIGGER_FREEZE_S = 3.0     -- s after a gate trigger (the vanilla consume comes ~1.5 s later)
local CONSUME_FREEZE_S = 5.0     -- s after an unexplained key-count drop (bit 0x2 follows within ~1 s)
local HYST_M        = 5.0        -- m beyond radius_m where a held key is kept (distance mode)
local HOOK_BAND_M   = 15.0       -- m beyond radius_m + HYST_M where the trigger hook reads owners
local RADIUS_MIN, RADIUS_MAX = 2.0, 30.0   -- radius_m bounds (gates >= 72.5 m apart: bands never overlap)
local GATES_MAX     = 16
local QTY_MAX       = 64         -- a larger key count read is treated as unknown
local ACTION_GAP_S  = 2.0
local ACTION_BUDGET = 128        -- native calls per boot, then remove-only
local FLAP_N, FLAP_S = 8, 60.0   -- FLAP_N calls within FLAP_S = flapping -> remove-only
local REMOVE_ONLY_CAP = 6        -- remove calls allowed after entering remove-only, then disarm
local VETO_POS_M    = 15.0       -- m: driver owner position -> block gate (a _ChallengeID that is not a block unit)
local SCOPE_STALE_S = 2.0        -- s: a scope entry older than this lost its POST (interactTriggerEvent is synchronous)
local SCOPE_CAP     = 8
local MARK_MAX_S    = 0.05       -- s: a module-level fallback mark (no hook storage) older than this is ignored
local PENDING_LOST_S = 1.0       -- s: a pending veto mark older than this lost its POST
-- instability reasons that may restore other unit values (a save load / sim): leak baseline + spent cache reset
local LOAD_REASONS  = { no_snapshot = true, no_in_game_mode = true, world_not_loaded = true, in_sim = true,
                        sim_unknown = true }
local MAX_COORD     = 1e6
local PHASE_PLAY    = 20         -- InGameModePhase.InGamePlay
local SIM_SUB_MODE  = 350128738  -- bridge/training_sim.py SIM_SUB_MODE_HASH
local SIM_SCENES    = { [1130435072] = true, [2900392339] = true }   -- bridge/training_sim.py SIM_SCENES
local SIM_SENTINEL  = 2870192522 -- bridge/training_sim.py SIM_SENTINEL_RESOURCE
local SIM_MAX_RES   = 4          -- bridge/training_sim.py SIM_MAX_RESOURCES
local SHELTER_SCENE = 3062156525 -- st13_100 (grant runner SHELTER_SCENES)
local RING_CAP, FREEZE_CAP = 64, 32
local MAX_ERR       = 120
local U32, TWO32    = 4294967295, 4294967296
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"
local INV, SM, UNIT, TRIG = "app.InventoryManager", "app.StateManager", "app.StateManager.Unit", "app.InteractTrigger"
local PAUSE = "app.PauseManager"
local DRIVER = "app.sm76_007_10PropDriver"   -- the Red Gate key driver
local CID_FIELD = "_ChallengeID"             -- UInt32 instance field = the gate unit hash
local QTY_PIN = 0x140291DD0                  -- getItemQuantity
-- same as FIELDS in outfit_unlock / weapon_state_guard (REField offset = TDB offset + 0x10)
local FIELDS = { { key = "hash", name = "Hash", offset = 0x10 }, { key = "bits", name = "StateBits", offset = 0x14 } }
-- Verified methods. pin = code pointer on the supported game build. Getters: signature +
-- declaring type only.
local METHODS = {
    { key = "qty", type = INV, name = "getItemQuantity", params = { "System.UInt32" }, ret = "System.Int32" },
    { key = "acquire", type = INV, name = "acquireInventoryItemMain",
      params = { "System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions" }, ret = "System.Void",
      pin = 0x140831110 },
    { key = "use", type = INV, name = "useInventoryItem", params = { "System.UInt32", "System.Int32" },
      ret = "System.Void", pin = 0x14062F8B0 },
    { key = "find", type = SM, name = "findUnit", params = { "System.UInt32" }, ret = UNIT, pin = 0x144F138F0 },
    { key = "apply", type = TRIG, name = "applyTrigger", params = { "via.GameObject[]" }, ret = "System.Void",
      pin = 0x14009BF70 },
    { key = "comp_go", type = "via.Component", name = "get_GameObject", params = {}, ret = "via.GameObject" },
    { key = "go_tr", type = "via.GameObject", name = "get_Transform", params = {}, ret = "via.Transform" },
    { key = "tr_pos", type = "via.Transform", name = "get_Position", params = {}, ret = "via.vec3" },
    -- required: unverified = install failed, never a freeze on every trigger
    { key = "go_name", type = "via.GameObject", name = "get_Name", params = {}, ret = "System.String" },
}
-- Veto pieces (counter mode). The interact pin is the code pointer of the hooked overload
-- (declaring app.sm76_007_10PropDriver).
local VETO_INTERACT = { key = "interact", type = DRIVER, name = "interactTriggerEvent", params = { TRIG },
                        ret = "System.Void", pin = 0x144983680 }
-- optional (owner position of a driver whose _ChallengeID is not a block unit; unverified = refuse such a gate)
local VETO_DRIVER_GO = { key = "driver_go", type = "app.DriverBase", name = "get_GameObject", params = {},
                         ret = "via.GameObject" }

local TOTALS = { "polls", "ticks", "gives", "removes", "reconciles", "trigger_stamps",
                 "trigger_unnamed", "trigger_other", "consumes_seen", "rises_seen", "hook_errors", "errors",
                 "remove_only_removes", "scopes", "scopes_pruned", "scopes_unmatched", "key_queries", "vetoes",
                 "veto_unknown_gate", "veto_by_position", "pass_owned", "pass_spent", "pass_no_block",
                 "pass_nearest_owned", "veto_errors", "leaks", "gives_partial", "pending_resets", "fallback_marks" }
local EVENT_ORDER = { "seq", "t", "kind", "action", "qty_before", "qty_after", "count", "target", "scene", "dist",
                      "reason" }
local FREEZE_ORDER = { "t", "window" }
local GATE_ORDER = { "scene", "unit", "owned", "dist", "bits" }
local VETO_ORDER = { "t", "scene", "how", "reason", "qty" }
local COUNT_ORDER = { "owned", "owned_unspent", "unknown" }
local BLOCK_ORDER = { "schema", "enabled", "state", "blocker", "mode", "mode_why", "veto", "boot_id", "pins",
                      "go_name", "keys_error", "radius_m", "gates", "counts", "window", "sim", "qty", "target_lo",
                      "target_hi", "nearest", "nearest_dist", "pos", "near_gate", "last_veto", "actions", "totals",
                      "last_error", "next_seq", "truncated", "events", "freezes" }

local S = { enabled = false, state = "off", blocker = nil, attempted = false, sdk = nil, md = {},
            fld = nil, pins = {}, go_name_ok = false, co = nil, keys_error = "not_loaded", keys_text = nil,
            keys_parsed = nil, keys_parse_err = nil, keys_written = nil, cfg = nil, owned_prev = {}, work_t = nil,
            stable_since = nil, window = nil, sim = nil, qty = nil, last_qty = nil, lo = nil, hi = nil, nearest = nil,
            nearest_dist = nil, pos = nil, near_any = false, trig_t = nil, consume_t = nil, action_t = nil,
            act_times = {}, actions = 0, ro_removes = 0, reconcile_from = "boot", totals = {},
            last_error = nil, seq = 0, truncated = false, ring = {}, freezes = {}, env = {},
            mode = nil, mode_why = nil, veto = false, thread = nil, zero_ptr = nil, vcfg = nil, by_unit = {},
            scope = {}, scope_n = 0, veto_pending = 0, pending_t = nil, fb_mark = nil, own_call = false,
            last_veto = nil, counts = nil, leak_base = {}, nearest_gate = nil }
for _, k in ipairs(TOTALS) do S.totals[k] = 0 end

local util = require("pragmata_ap.util")
local clock = util.clock
local function ms(t) return math.floor(t * 1000) end
local function round2(v) return math.floor(v * 100 + 0.5) / 100 end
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
local function low32(v)                          -- hook arg / retval (void*) -> low 32 bits, or nil
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    return v % TWO32
end
local function finite(v) return type(v) == "number" and v == v and v > -MAX_COORD and v < MAX_COORD end
local full_name = util.full_name
-- a AND b for 32-bit non-negative integers (arithmetic only; same as weapon_state_guard.band)
local function band(a, b)
    local r, p = 0, 1
    for _ = 1, 32 do
        if a % 2 == 1 and b % 2 == 1 then r = r + p end
        a, b, p = math.floor(a / 2), math.floor(b / 2), p * 2
    end
    return r
end
local function dist(p, q)
    local dx, dy, dz = p[1] - q[1], p[2] - q[2], p[3] - q[3]
    return math.sqrt(dx * dx + dy * dy + dz * dz)
end

local function emit(e)
    e.seq, e.__order = S.seq, EVENT_ORDER
    S.seq = S.seq + 1
    S.ring[#S.ring + 1] = e
    if #S.ring > RING_CAP then table.remove(S.ring, 1); S.truncated = true end
end

-- the current decision / freeze reason; a change is kept in the freeze ring
local function set_window(now, w)
    if S.window == w then return end
    S.window = w
    S.freezes[#S.freezes + 1] = { __order = FREEZE_ORDER, t = ms(now), window = w }
    if #S.freezes > FREEZE_CAP then table.remove(S.freezes, 1) end
end

-- the cached gate unit bits (veto spent test) of the current and the last valid block -> unknown (fail closed)
local function clear_bits()
    for _, cfg in ipairs({ S.cfg, S.vcfg }) do
        if cfg ~= nil then for _, g in ipairs(cfg.gates) do g.bits = nil end end
    end
end

-- any unstable observation: no call until SETTLE_S of stable polls again; the next decision is a reconcile.
-- reset = a load-class reason (save load / sim: units may be restored): only then the leak
-- baseline and the spent cache go (the gate dialog pauses the game and bit 0x2 flips inside
-- that pause / its mini-demo).
local function unstable(now, why, reset)
    S.stable_since, S.last_qty = nil, nil
    if reset then S.leak_base = {}; clear_bits() end
    if S.reconcile_from == nil then S.reconcile_from = why end
    set_window(now, why)
end

-- armed or remove-only: the poll and the trigger hook work
local function active() return S.state == "armed" or S.state == "remove_only" end

-- Full stop for the boot, logged loudly (a raising / unconfirmed REMOVE, or the remove-only cap): poll and hook go idle
local function disarm(now, why, err)
    if not active() then return end
    S.state, S.blocker = "disarmed", why
    S.last_error = string.sub("DISARMED " .. why .. (err ~= nil and (": " .. tostring(err)) or ""), 1, MAX_ERR)
    emit({ t = ms(now), kind = "disarm", reason = why, qty_before = S.qty, scene = S.nearest,
           dist = S.nearest_dist and round2(S.nearest_dist) or nil })
    set_window(now, "disarmed")
    pcall(function()
        local lg = rawget(_G, "log")
        if type(lg) == "table" and type(lg.warn) == "function" then
            lg.warn("[pragmata_ap.red_gate_sync] DISARMED: " .. why .. "; generic key count " .. tostring(S.qty))
        end
    end)
end

-- Remove-only (sticky for the boot): after the action budget, flapping or a failed give, no more gives; removals
-- continue up to REMOVE_ONLY_CAP calls. A failed remove or the exhausted cap disarms the sync; the veto stays.
local function remove_only(now, why, err)
    if S.state ~= "armed" then return end
    S.state, S.blocker, S.ro_removes = "remove_only", why, 0
    if err ~= nil then S.last_error = err end
    emit({ t = ms(now), kind = "remove_only", reason = why, qty_before = S.qty, scene = S.nearest,
           dist = S.nearest_dist and round2(S.nearest_dist) or nil })
    set_window(now, "remove_only")
end

-- the rest of this boot in the distance mode (a veto leak)
local function to_distance(now, why, scene)
    if S.mode == "distance" then return end
    S.mode, S.mode_why = "distance", why
    clear_bits()                                             -- re-read before the veto trusts "spent" again
    emit({ t = ms(now), kind = "mode", action = "distance", reason = why, scene = scene })
end

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
-- opts = { enabled } (strict boolean).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    if not S.enabled then S.state, S.blocker = "off", nil
    elseif not S.attempted then S.state, S.blocker = "pending", "pending_install" end
    return S.enabled
end
function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end
local function armed() return S.enabled and active() end

-- ---------------------------------------------------------------------------
-- Pure snapshot predicates
-- ---------------------------------------------------------------------------
-- true inside a training sim, false when known otherwise, nil when unknown (same as weapon_state_guard.sim_state).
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
    local inv = snap.inventory
    if sim ~= true and type(inv) == "table" and inv.known == true and type(inv.resources) == "table"
            and #inv.resources > 0 and #inv.resources <= SIM_MAX_RES then
        for _, r in ipairs(inv.resources) do
            if type(r) == "table" and r.id == SIM_SENTINEL then sim = true end
        end
    end
    return sim
end

-- Stable gameplay from this poll's snapshot. -> true | false, reason
local function gameplay(snap)
    if type(snap) ~= "table" then return false, "no_snapshot" end
    local gm = snap.game_mode
    if type(gm) ~= "table" or gm.status ~= "ok" or gm.in_game_mode_present ~= true then
        return false, "no_in_game_mode"
    end
    if gm.is_in_gameplay ~= true or gm.current_phase ~= PHASE_PLAY or gm.is_playable ~= true then
        return false, "not_playable"
    end
    if gm.is_mode_transition_requested ~= false then return false, "mode_transition" end
    local rd = snap.readiness
    if type(rd) ~= "table" or rd.world_loaded ~= true then return false, "world_not_loaded" end
    local sc = snap.scene
    if type(sc) ~= "table" or sc.transitioning ~= false then return false, "scene_transition" end
    return true, nil
end

local function in_shelter(snap)
    local sc = type(snap) == "table" and snap.scene or nil
    if type(sc) ~= "table" or type(sc.current_hashes) ~= "table" then return false end
    for _, h in ipairs(sc.current_hashes) do if h == SHELTER_SCENE then return true end end
    return false
end

-- Pure distance decision. gates = parsed block gates; pos = {x, y, z}; bits_of(g) -> bits | nil, called only for owned
-- gates within radius + HYST_M. -> lo, hi, info (allowed key count range)  |  nil, reason, info
-- Distance mode (fallback when a veto piece does not verify or hook): target is 1 only while the player is within
-- radius_m of an owned, unopened gate; a held key is kept up to HYST_M further out. Nothing is given in the Shelter.
function M.decide(pos, gates, radius, shelter, bits_of)
    local lo, hi, info = 0, 0, { scene = nil, dist = nil, active = nil }
    for _, g in ipairs(gates) do
        local d = dist(pos, g.pos)
        g.dist, g.bits = d, nil
        if info.dist == nil or d < info.dist then info.scene, info.dist = g.scene, d end
        if g.owned and d <= radius + HYST_M then
            local b = bits_of(g)
            g.bits = b
            if b == nil then info.active = g.scene; return nil, "unit_unknown", info end
            if band(b, SPENT_BIT) == 0 then
                hi = 1
                info.active = g.scene
                if d <= radius and not shelter then lo = 1 end
            end
        end
    end
    return lo, hi, info
end
-- Pure counter decision (default mode when the veto verifies). bits_of(g) is called for every gate (unowned ones
-- feed the leak check and the veto's spent test). -> lo, hi, counts: lo = owned gates whose unit is known and not
-- yet spent (bit 0x2 clear); hi = lo + owned gates with an unknown unit. qty < lo gives lo - qty keys, qty > hi
-- removes qty - hi, so a popup only appears when the count rises. No position is involved: gate units are global
-- StateManager units.
-- appears when the count rises. No position is involved: gate units are global StateManager units.
function M.count_target(gates, bits_of)
    local c = { __order = COUNT_ORDER, owned = 0, owned_unspent = 0, unknown = 0 }
    for _, g in ipairs(gates) do
        local b = bits_of(g)
        g.bits = b
        if g.owned then
            c.owned = c.owned + 1
            if b == nil then c.unknown = c.unknown + 1
            elseif band(b, SPENT_BIT) == 0 then c.owned_unspent = c.owned_unspent + 1 end
        end
    end
    return c.owned_unspent, c.owned_unspent + c.unknown, c
end

-- ---------------------------------------------------------------------------
-- Key file (from the work tick only; never inside a hook). Same freshness rules as weapon_state_guard.
-- ---------------------------------------------------------------------------
-- doc -> { radius, gates = { {scene, unit, pos, owned} } }, or nil + error.
function M.parse_block(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local b = doc.red_gate_sync
    if b == nil then return nil, "block_absent" end
    if type(b) ~= "table" then return nil, "block_not_object" end
    if b.schema ~= BLOCK_SCHEMA then return nil, "block_schema" end
    if b.generic_key_id ~= KEY_ID then return nil, "generic_key_id" end
    local r = b.radius_m
    if type(r) ~= "number" or r ~= r or r < RADIUS_MIN or r > RADIUS_MAX then return nil, "radius_m" end
    local gl = b.gates
    if type(gl) ~= "table" or #gl < 1 or #gl > GATES_MAX then return nil, "gates" end
    local out, seen = {}, {}
    for i = 1, #gl do
        local g = gl[i]
        if type(g) ~= "table" then return nil, "gate_" .. i end
        if type(g.scene) ~= "string" or not string.find(g.scene, "^st%d%d_%d%d%d$") then
            return nil, "gate_scene_" .. i
        end
        local u = uint(g.unit)
        if u ~= nil and math.tointeger ~= nil then u = math.tointeger(u) or u end   -- a JSON float -> integer arg
        if u == nil or u == 0 or seen[u] then return nil, "gate_unit_" .. i end
        local p = g.pos
        if type(p) ~= "table" or #p ~= 3 or not (finite(p[1]) and finite(p[2]) and finite(p[3])) then
            return nil, "gate_pos_" .. i
        end
        if type(g.owned) ~= "boolean" then return nil, "gate_owned_" .. i end
        seen[u] = true
        out[#out + 1] = { scene = g.scene, unit = u, pos = { p[1], p[2], p[3] }, owned = g.owned }
    end
    return { radius = r, gates = out }
end

local function keys_clear(err) S.cfg, S.keys_error = nil, err end

local function note_owned(now)
    local cur = {}
    for _, g in ipairs(S.cfg.gates) do
        cur[g.scene] = g.owned
        if S.owned_prev[g.scene] ~= nil and S.owned_prev[g.scene] ~= g.owned then
            emit({ t = ms(now), kind = "owned", action = g.owned and "received" or "lost", scene = g.scene })
        end
    end
    S.owned_prev = cur
end

local function load_keys(now)
    local open = S.env.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then S.keys_text = nil; keys_clear("missing"); return end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then S.keys_text = nil; keys_clear("unreadable"); return end
    if #data > KEYS_MAX_READ then S.keys_text = nil; keys_clear("too_large"); return end
    if data ~= S.keys_text then
        S.keys_text = data
        S.keys_parsed, S.keys_parse_err, S.keys_written = nil, nil, nil
        local loader = S.env.json_load
        if loader == nil and type(json) == "table" then loader = json.load_file end
        if type(loader) ~= "function" then S.keys_parse_err = "json_unavailable"
        else
            local jok, doc = pcall(loader, KEYS_PATH)
            if not jok then S.keys_parse_err = "invalid_json"
            else
                S.keys_parsed, S.keys_parse_err = M.parse_block(doc)
                if type(doc) == "table" then S.keys_written = doc.written_at end
            end
        end
    end
    if S.keys_parsed == nil then keys_clear(S.keys_parse_err or "invalid_json"); return end
    local tf = S.env.time or os.time
    local tok, nowt = pcall(tf)
    local wa = S.keys_written
    if type(wa) ~= "number" or wa ~= wa then keys_clear("written_at_missing"); return end
    if not tok or type(nowt) ~= "number" or nowt - wa > KEYS_MAX_AGE then keys_clear("written_at_stale"); return end
    S.cfg, S.keys_error = S.keys_parsed, nil
    if S.vcfg ~= S.cfg then                                  -- the veto keeps the last valid block of this boot
        local by = {}
        for _, g in ipairs(S.cfg.gates) do by[g.unit] = g end
        S.vcfg, S.by_unit = S.cfg, by
    end
    note_owned(now)
end

-- ---------------------------------------------------------------------------
-- Install (one-shot metadata verification + hooks; never retried)
-- ---------------------------------------------------------------------------
local function fail(code) error({ code = code }, 0) end
local function code_of(e) return (type(e) == "table" and type(e.code) == "string") and e.code or short("verify", e) end

local function verify_field(utd, spec)
    local f = utd:get_field(spec.name)
    if f == nil or f:get_name() ~= spec.name or full_name(f:get_declaring_type()) ~= UNIT
            or full_name(f:get_type()) ~= "System.UInt32" or f:is_static() ~= false or f:is_literal() ~= false
            or f:get_offset_from_base() ~= spec.offset then
        fail("field_" .. spec.name)
    end
    return f
end

local function verify_method(sdk_, spec)
    local td = sdk_.find_type_definition(spec.type)
    if full_name(td) ~= spec.type then fail("type_" .. spec.key) end
    local md = td:get_method(spec.name .. "(" .. table.concat(spec.params, ", ") .. ")")
    if md == nil then md = td:get_method(spec.name) end
    if md == nil or md:get_name() ~= spec.name then fail("method_" .. spec.key) end
    local pts = md:get_param_types()
    if md:get_num_params() ~= #spec.params or (#spec.params > 0 and pts == nil) then fail("signature_" .. spec.key) end
    for i, pn in ipairs(spec.params) do
        if full_name(pts[i]) ~= pn then fail("signature_" .. spec.key) end
    end
    if full_name(md:get_return_type()) ~= spec.ret or md:is_static() ~= false
            or full_name(md:get_declaring_type()) ~= spec.type then
        fail("signature_" .. spec.key)
    end
    if spec.pin ~= nil then
        local ok, p = pcall(function() return sdk_.to_int64(md:get_function()) end)
        if not ok or type(p) ~= "number" or p == 0 then fail("fn_nil_" .. spec.key) end
        S.pins[spec.key] = string.format("0x%X", p)
        if p ~= spec.pin then fail("pin_" .. spec.key) end
    end
    return md
end

-- Veto pieces. -> interact method, thread table, zero retval, driver_go method | nil (errors = fail codes)
local function verify_veto(sdk_)
    local dtd = sdk_.find_type_definition(DRIVER)
    if full_name(dtd) ~= DRIVER then fail("veto_driver_type") end
    local f = dtd:get_field(CID_FIELD)
    if f == nil or f:get_name() ~= CID_FIELD or full_name(f:get_type()) ~= "System.UInt32" or f:is_static() ~= false
            or full_name(f:get_declaring_type()) ~= DRIVER then
        fail("veto_field_ChallengeID")
    end
    local im = verify_method(sdk_, VETO_INTERACT)
    local qok, qp = pcall(function() return sdk_.to_int64(S.md.qty:get_function()) end)
    if not qok or type(qp) ~= "number" or qp == 0 then fail("fn_nil_qty") end
    S.pins.qty = string.format("0x%X", qp)
    if qp ~= QTY_PIN then fail("pin_qty") end
    local th = rawget(_G, "thread")
    if type(th) ~= "table" or type(th.get_hook_storage) ~= "function" then fail("veto_hook_storage") end
    if type(th.get_id) ~= "function" then fail("veto_thread_id") end
    if type(sdk_.to_ptr) ~= "function" then fail("veto_to_ptr") end
    local zok, zp = pcall(sdk_.to_ptr, 0)
    if not zok or zp == nil then fail("veto_to_ptr") end
    local dgo = nil
    local aok, isa = pcall(function() return dtd:is_a("app.DriverBase") end)
    if aok and isa == true then
        local gok, m = pcall(verify_method, sdk_, VETO_DRIVER_GO)
        if gok then dgo = m end
    end
    return im, th, zp, dgo
end

local trig_pre, trig_post, scope_pre, scope_post, qty_pre, qty_post   -- forward (hook section)

-- deps = { sdk = <sdk> }.
function M.try_install(deps)
    if not S.enabled or S.attempted then return S.state end
    S.attempted = true
    local sdk_ = type(deps) == "table" and deps.sdk or nil
    if type(sdk_) ~= "table" or type(sdk_.find_type_definition) ~= "function"
            or type(sdk_.get_managed_singleton) ~= "function" or type(sdk_.to_int64) ~= "function"
            or type(sdk_.hook) ~= "function" or type(sdk_.to_managed_object) ~= "function"
            or type(sdk_.get_primary_camera) ~= "function" or type(sdk_.PreHookResult) ~= "table"
            or sdk_.PreHookResult.CALL_ORIGINAL == nil then
        S.state, S.blocker = "failed", "sdk_unavailable"
        return S.state
    end
    local ok, e = pcall(function()
        local utd = sdk_.find_type_definition(UNIT)
        if full_name(utd) ~= UNIT then fail("unit_type") end
        if utd:is_value_type() ~= false then fail("unit_value_type") end   -- findUnit must return the stored object
        local fld = {}
        for _, spec in ipairs(FIELDS) do fld[spec.key] = verify_field(utd, spec) end
        local md = {}
        for _, spec in ipairs(METHODS) do md[spec.key] = verify_method(sdk_, spec) end
        S.md, S.fld, S.sdk, S.co = md, fld, sdk_, sdk_.PreHookResult.CALL_ORIGINAL
        S.go_name_ok = md.go_name ~= nil
    end)
    if not ok then
        S.state, S.md, S.fld, S.sdk = "failed", {}, nil, nil
        if type(e) == "table" and type(e.code) == "string" then S.blocker = e.code
        else S.blocker, S.last_error = "verify_error", short("install", e) end
        return S.state
    end
    local hok, herr = pcall(sdk_.hook, S.md.apply, trig_pre, trig_post)
    if not hok then
        S.state, S.blocker, S.last_error = "failed", "hook_failed", short("hook", herr)
        return S.state
    end
    S.state, S.blocker = "armed", nil
    -- mode: counter + veto only when every veto piece verifies and both hooks install; else distance (logged)
    S.mode = "distance"
    local vok, im, th, zp, dgo = pcall(verify_veto, sdk_)
    if not vok then
        S.mode_why = code_of(im)
    else
        S.thread, S.zero_ptr, S.md.interact, S.md.driver_go = th, zp, im, dgo
        if not pcall(sdk_.hook, S.md.qty, qty_pre, qty_post) then S.mode_why = "veto_hook_failed_qty"
        elseif not pcall(sdk_.hook, im, scope_pre, scope_post) then S.mode_why = "veto_hook_failed_interact"
        else S.veto, S.mode, S.mode_why = true, "counter", nil end
    end
    emit({ t = ms(clock()), kind = "mode", action = S.mode, reason = S.mode_why })
    return S.state
end

-- ---------------------------------------------------------------------------
-- Game reads (inside pcall by every caller)
-- ---------------------------------------------------------------------------
local function singleton(name)
    local o = S.sdk.get_managed_singleton(name)
    if o == nil or full_name(o:get_type_definition()) ~= name then return nil end
    return o
end

-- key count, or nil (unreadable / out of range). The own-call flag keeps the veto out of our read.
local function read_qty(inv)
    S.own_call = true
    local ok, v = pcall(function() return S.md.qty:call(inv, KEY_ID) end)
    S.own_call = false
    if not ok then error(v, 0) end
    if type(v) ~= "number" and v ~= nil then v = v:get_field("m_value") end     -- boxed
    v = uint(v)
    if v == nil or v > QTY_MAX then return nil end
    return v
end

-- gate unit StateBits, or nil (absent / wrong type / hash mismatch / unreadable)
local function read_unit(mgr, id)
    local u = S.md.find:call(mgr, id)
    if u == nil then return nil end
    if full_name(u:get_type_definition()) ~= UNIT then return nil end
    if uint(S.fld.hash:get_data(u)) ~= id then return nil end
    return uint(S.fld.bits:get_data(u))
end

-- app.PauseManager._CurrentPauseList size (field reads, same as the grant runner's weapon pause gate), or nil
local function pause_count()
    local mgr = S.sdk.get_managed_singleton(PAUSE)
    if mgr == nil then return nil end
    local list = mgr:get_field("_CurrentPauseList")
    if list == nil then return nil end
    local n = list:get_field("_size")
    if type(n) ~= "number" then n = list:call("get_Count") end
    n = uint(n)
    if n == nil or n > 4096 then return nil end
    return n
end

-- world position {x, y, z} of a GameObject, or nil
local function go_pos(go)
    if go == nil then return nil end
    local tr = S.md.go_tr:call(go)
    if tr == nil then return nil end
    local v = S.md.tr_pos:call(tr)
    if v == nil then return nil end
    local x, y, z = v.x, v.y, v.z
    if not (finite(x) and finite(y) and finite(z)) then return nil end
    return { x, y, z }
end

-- primary camera world position {x, y, z}, or nil
local function cam_pos()
    local cam = S.sdk.get_primary_camera()
    if cam == nil then return nil end
    return go_pos(S.md.comp_go:call(cam))
end

-- ---------------------------------------------------------------------------
-- Hook: app.InteractTrigger.applyTrigger(via.GameObject[]) -- stamp only (O(1); no work while far from every gate)
-- ---------------------------------------------------------------------------
trig_pre = function(args)
    if not active() or not S.near_any then return S.co end
    local ok, e = pcall(function()
        local now = clock()
        local this = S.sdk.to_managed_object(args[2])
        local owner = this ~= nil and this:get_field("_Owner") or nil
        local name = nil
        if owner ~= nil and S.md.go_name ~= nil then name = S.md.go_name:call(owner) end
        if type(name) ~= "string" then
            S.trig_t = now                                -- owner unknown near a gate: freeze anyway
            S.totals.trigger_unnamed = S.totals.trigger_unnamed + 1
        elseif string.sub(name, 1, #GATE_PREFIX) == GATE_PREFIX then
            S.trig_t = now
            S.totals.trigger_stamps = S.totals.trigger_stamps + 1
        else
            S.totals.trigger_other = S.totals.trigger_other + 1
        end
    end)
    if not ok then
        S.trig_t = clock()
        S.totals.hook_errors = S.totals.hook_errors + 1
        S.last_error = short("hook", e)
    end
    return S.co
end
trig_post = function(retval) return retval end

-- ---------------------------------------------------------------------------
-- Veto hooks (counter mode). Scope = app.sm76_007_10PropDriver.interactTriggerEvent(app.InteractTrigger).
-- ---------------------------------------------------------------------------
local function thread_id()
    local th = S.thread
    if th == nil or type(th.get_id) ~= "function" then return nil end
    local ok, v = pcall(th.get_id)
    if ok then return v end
    return nil
end

local function storage()
    local ok, st = pcall(S.thread.get_hook_storage)
    if ok and type(st) == "table" then return st end
    return nil
end

local function prune(now)
    while S.scope_n > 0 and (now - S.scope[1].t > SCOPE_STALE_S or now < S.scope[1].t) do
        table.remove(S.scope, 1)
        S.scope_n = S.scope_n - 1
        S.totals.scopes_pruned = S.totals.scopes_pruned + 1
    end
end

-- nearest block gate within VETO_POS_M of p, or nil
local function gate_at(p)
    local cfg, best, bd = S.vcfg, nil, nil
    if cfg == nil or p == nil then return nil end
    for _, g in ipairs(cfg.gates) do
        local d = dist(p, g.pos)
        if bd == nil or d < bd then best, bd = g, d end
    end
    if bd ~= nil and bd <= VETO_POS_M then return best end
    return nil
end

-- which block gate this driver call belongs to: e.gate (nil = unknown), e.how = cid | position | unknown | not_driver
local function identify(e, args)
    local this = S.sdk.to_managed_object(args[2])
    if this == nil or full_name(this:get_type_definition()) ~= DRIVER then e.how = "not_driver"; return end
    local cid = uint(this:get_field(CID_FIELD))
    e.cid = cid
    local g = cid ~= nil and S.by_unit[cid] or nil
    if g ~= nil then e.gate, e.how = g, "cid"; return end
    if S.md.driver_go ~= nil then
        g = gate_at(go_pos(S.md.driver_go:call(this)))
        if g ~= nil then e.gate, e.how = g, "position"; return end
    end
    e.how = "unknown"
end

local function scope_push(args)
    local now = clock()
    prune(now)
    if S.scope_n >= SCOPE_CAP then
        table.remove(S.scope, 1)
        S.scope_n = S.scope_n - 1
        S.totals.scopes_pruned = S.totals.scopes_pruned + 1
    end
    local e = { t = now, tid = thread_id(), gate = nil, how = "error" }
    S.scope_n = S.scope_n + 1                  -- pushed first: an identity error still leaves a (refusing) scope
    S.scope[S.scope_n] = e
    S.totals.scopes = S.totals.scopes + 1
    local st = storage()
    if st ~= nil then st.rgs_scope = e
    else to_distance(now, "veto_no_storage") end              -- the POST cannot pop it (pruned after 2 s)
    local ok, err = pcall(identify, e, args)
    if not ok then e.gate, e.how = nil, "error"; S.totals.veto_errors = S.totals.veto_errors + 1;
        S.last_error = short("identify", err) end
end

local function scope_pop()
    local st = storage()
    local e = st ~= nil and st.rgs_scope or nil
    if e == nil then return end
    st.rgs_scope = nil
    for i = S.scope_n, 1, -1 do
        if S.scope[i] == e then table.remove(S.scope, i); S.scope_n = S.scope_n - 1; return end
    end
    S.totals.scopes_unmatched = S.totals.scopes_unmatched + 1     -- pruned before its POST came
end

scope_pre = function(args)
    if S.veto then
        local ok, err = pcall(scope_push, args)
        if not ok then S.totals.veto_errors = S.totals.veto_errors + 1; S.last_error = short("scope", err) end
    end
    return S.co
end
scope_post = function(retval)
    if S.scope_n > 0 then pcall(scope_pop) end
    return retval
end

-- refuse this gate? -> true | false, reason
-- Veto: interactTriggerEvent PRE/POST keeps a scope {gate of _ChallengeID, thread, time}; getItemQuantity(2429803748)
-- inside a refused gate's scope returns 0 from its POST, so the game takes its own no-key branch (dialog, nothing
-- consumed).
-- Refuse = a gate of the last valid block that is not owned and not spent. A _ChallengeID that is not a block unit is
-- matched by the driver's owner position, else refused. No block seen this boot means never a veto.
local function refuse(e)
    if S.vcfg == nil then return false, "no_block" end        -- no block this boot (old seeds): vanilla gates
    local g = e.gate
    if g == nil then                                            -- the player's nearest gate, if owned + unopened
        local ng, nd = S.nearest_gate, S.nearest_dist
        if ng ~= nil and nd ~= nil and nd <= VETO_POS_M and ng.owned and ng.bits ~= nil
                and band(ng.bits, SPENT_BIT) == 0 then
            return false, "nearest_owned"
        end
        return true, "unknown_gate"
    end
    if g.owned then return false, "owned" end
    if g.bits ~= nil and band(g.bits, SPENT_BIT) ~= 0 then return false, "spent" end   -- UnlockEnter: no key needed
    return true, "unowned"
end

local function qty_mark(args)
    local id = low32(S.sdk.to_int64(args[3]))
    if id ~= KEY_ID then return end
    local now, tid = clock(), thread_id()
    local e = nil
    for i = S.scope_n, 1, -1 do                                   -- innermost scope of THIS thread
        local c = S.scope[i]
        if (c.tid == nil or tid == nil or c.tid == tid) and now >= c.t and now - c.t <= SCOPE_STALE_S then
            e = c; break
        end
    end
    if e == nil then return end
    S.totals.key_queries = S.totals.key_queries + 1
    local v, why = refuse(e)
    local scene = e.gate and e.gate.scene or nil
    if not v then
        S.totals["pass_" .. why] = S.totals["pass_" .. why] + 1
        emit({ t = ms(now), kind = "gate_query", action = "pass", reason = why, scene = scene })
        return
    end
    e.why = why
    local st = storage()
    if st ~= nil then st.rgs_veto = e
    else                                                        -- never fail open; distance for the boot
        S.fb_mark = { tid = tid, t = now, e = e }
        S.totals.fallback_marks = S.totals.fallback_marks + 1
        to_distance(now, "veto_no_storage")
    end
    S.veto_pending, S.pending_t = S.veto_pending + 1, now
end

local function qty_override(retval)
    local now = clock()
    local st = storage()
    local e = st ~= nil and st.rgs_veto or nil
    if e ~= nil then st.rgs_veto = nil
    else                                                        -- fallback mark: same thread, <= MARK_MAX_S old
        local fb, tid = S.fb_mark, thread_id()
        if fb == nil or now < fb.t or now - fb.t > MARK_MAX_S or not (fb.tid == nil or tid == nil or fb.tid == tid) then
            return nil
        end
        e, S.fb_mark = fb.e, nil
    end
    S.veto_pending = math.max(0, S.veto_pending - 1)
    local scene = e.gate and e.gate.scene or nil
    local okq, orig = pcall(function() return low32(S.sdk.to_int64(retval)) end)
    if not okq then orig = nil end
    if e.how == "position" then S.totals.veto_by_position = S.totals.veto_by_position + 1 end
    if e.why == "unknown_gate" then S.totals.veto_unknown_gate = S.totals.veto_unknown_gate + 1 end
    emit({ t = ms(now), kind = "veto", action = e.how, qty_before = orig, scene = scene, reason = e.why })
    S.last_veto = { __order = VETO_ORDER, t = ms(now), scene = scene, how = e.how, reason = e.why, qty = orig }
    S.totals.vetoes = S.totals.vetoes + 1
    return S.zero_ptr
end

qty_pre = function(args)
    if S.scope_n == 0 or not S.veto or S.own_call then return S.co end   -- hot path: one compare
    local ok, err = pcall(qty_mark, args)
    if not ok then S.totals.veto_errors = S.totals.veto_errors + 1; S.last_error = short("veto", err) end
    return S.co
end
qty_post = function(retval)
    if S.veto_pending <= 0 then return retval end
    local ok, v = pcall(qty_override, retval)
    if ok and v ~= nil then return v end
    return retval
end

-- ---------------------------------------------------------------------------
-- Native calls
-- ---------------------------------------------------------------------------
local function act(now, inv, kind, qty, n, target, info)
    local scene = info.active or info.scene
    local d = (info.dist ~= nil) and round2(info.dist) or nil
    if S.state == "armed" then
        if S.actions >= ACTION_BUDGET then remove_only(now, "action_budget"); return end
        if #S.act_times >= FLAP_N and now - S.act_times[1] < FLAP_S then remove_only(now, "flapping"); return end
    else                                                    -- remove-only: only removes reach here; own cap
        if kind ~= "remove" then return end
        if S.ro_removes >= REMOVE_ONLY_CAP then disarm(now, "remove_only_cap"); return end
        S.ro_removes = S.ro_removes + 1
        S.totals.remove_only_removes = S.totals.remove_only_removes + 1
    end
    S.action_t = now
    S.actions = S.actions + 1
    S.act_times[#S.act_times + 1] = now
    if #S.act_times > FLAP_N then table.remove(S.act_times, 1) end
    local want = (kind == "give") and qty + n or qty - n
    pcall(rawset, _G, AP_GRANT_FLAG_KEY, { red_gate_sync = kind, t = now })
    S.own_call = true
    local ok, err = pcall(function()
        if kind == "give" then return S.md.acquire:call(inv, KEY_ID, n, nil) end
        return S.md.use:call(inv, KEY_ID, n)
    end)
    S.own_call = false
    pcall(rawset, _G, AP_GRANT_FLAG_KEY, nil)
    local back = nil
    if ok then
        local rok, q = pcall(read_qty, inv)
        if rok then back = q end
    end
    -- a give that added some but not all keys is progress (the rest follows next tick), not a failure
    local status = "called"
    if not ok then status = "raised"
    elseif back ~= want then
        status = (kind == "give" and back ~= nil and back > qty and back < want) and "partial" or "unconfirmed"
    end
    emit({ t = ms(now), kind = kind, action = status, qty_before = qty, qty_after = back,
           count = n, target = target, scene = scene, dist = d })
    S.last_qty, S.qty = back, back
    if status == "partial" then
        S.totals.gives_partial = S.totals.gives_partial + 1
        table.remove(S.act_times)                              -- bounded progress toward lo: no flap evidence
        set_window(now, "give_partial")
        return
    end
    -- a failed GIVE (raise / zero progress / over-add) may have left a key: remove-only drives it back down;
    -- a failed REMOVE is a loud full stop
    local stop = (kind == "give") and remove_only or disarm
    if not ok then stop(now, kind .. "_raised", short(kind, err)); return end
    if back ~= want then stop(now, kind .. "_unconfirmed"); return end
    S.totals[kind == "give" and "gives" or "removes"] = S.totals[kind == "give" and "gives" or "removes"] + 1
    set_window(now, kind)
end

-- Counter mode leak check: an unowned gate gaining 0x2 inside continuous stable gameplay (baseline reset when unstable)
local function leak_check(now, cfg)
    for _, g in ipairs(cfg.gates) do
        local b = g.bits
        if not g.owned and b ~= nil then
            local prev = S.leak_base[g.unit]
            if prev ~= nil and band(prev, SPENT_BIT) == 0 and band(b, SPENT_BIT) ~= 0 then
                S.totals.leaks = S.totals.leaks + 1
                emit({ t = ms(now), kind = "leak", action = "unowned_opened", scene = g.scene })
                to_distance(now, "leak:" .. g.scene, g.scene)
            end
            S.leak_base[g.unit] = b
        end
    end
end

-- One work tick (stable gameplay already established by the caller); sets S.window. All must hold, else freeze (no
-- inventory call): fresh valid block; not in a sim; gameplay, playable, no mode transition; no pause; no runner grant
-- call in flight; SETTLE_S of stable state; TRIGGER_FREEZE_S since a gate trigger and CONSUME_FREEZE_S since an
-- unexplained key drop; key count and gate units known; ACTION_GAP_S since our last call.
local function work(now, snap)
    local kok, kerr = pcall(load_keys, now)
    if not kok then keys_clear("load_error"); S.last_error = short("keys", kerr) end
    if S.cfg == nil then
        S.near_any, S.stable_since, S.last_qty = false, nil, nil
        if S.reconcile_from == nil then S.reconcile_from = "idle" end
        set_window(now, "idle:" .. tostring(S.keys_error))
        return
    end
    local cfg = S.cfg
    local pok, pn = pcall(pause_count)
    if not pok or pn == nil then unstable(now, "pause_unknown"); return end
    if pn > 0 then unstable(now, "paused"); return end
    local cok, pos = pcall(cam_pos)
    if not cok then pos = nil end
    S.pos = pos
    local near = pos == nil
    if pos ~= nil then
        local nd, ng = nil, nil
        for _, g in ipairs(cfg.gates) do
            local d = dist(pos, g.pos)
            g.dist = d
            if nd == nil or d < nd then nd, ng = d, g end
            if d <= cfg.radius + HYST_M + HOOK_BAND_M then near = true end
        end
        S.nearest, S.nearest_dist, S.nearest_gate = ng and ng.scene, nd, ng
    else
        S.nearest_gate = nil
    end
    S.near_any = near
    local iok, inv = pcall(singleton, INV)
    if not iok or inv == nil then S.qty, S.last_qty = nil, nil; set_window(now, "no_inventory"); return end
    local qok, qty = pcall(read_qty, inv)
    if not qok then qty = nil end
    S.qty = qty
    if qty == nil then S.last_qty = nil; set_window(now, "qty_unknown"); return end
    local settled = S.stable_since ~= nil and now - S.stable_since >= SETTLE_S
    if S.last_qty ~= nil and qty ~= S.last_qty then         -- not our call (ours update last_qty)
        if qty < S.last_qty then
            S.consume_t = now
            S.totals.consumes_seen = S.totals.consumes_seen + 1
        else S.totals.rises_seen = S.totals.rises_seen + 1 end
        if settled then
            emit({ t = ms(now), kind = "observed", action = qty < S.last_qty and "qty_drop" or "qty_rise",
                   qty_before = S.last_qty, qty_after = qty, scene = S.nearest,
                   dist = S.nearest_dist and round2(S.nearest_dist) or nil })
        end
    end
    S.last_qty = qty
    local mgr = nil
    local function bits_of(g)
        if mgr == nil then
            local sok, m = pcall(singleton, SM)                 -- a raise = unit unknown
            mgr = sok and m or nil
        end
        if mgr == nil then return nil end
        local bok, b = pcall(read_unit, mgr, g.unit)
        if bok then return b end
        return nil
    end
    if S.mode == "counter" then                              -- units every tick (veto spent test + leak check)
        local lo, hi, c = M.count_target(cfg.gates, bits_of)
        S.counts = c
        leak_check(now, cfg)
        if S.mode == "counter" then S.lo, S.hi = lo, hi end
    end
    if not settled then set_window(now, "settling"); return end
    if S.trig_t ~= nil and now >= S.trig_t and now - S.trig_t < TRIGGER_FREEZE_S then
        set_window(now, "gate_trigger"); return
    end
    if S.consume_t ~= nil and now >= S.consume_t and now - S.consume_t < CONSUME_FREEZE_S then
        set_window(now, "gate_consume"); return
    end
    local lo, hi, info
    if S.mode == "counter" then
        lo, hi = S.lo, S.hi
        info = { scene = S.nearest, dist = S.nearest_dist, active = nil }
    else
        if pos == nil then set_window(now, "pos_unknown"); return end
        lo, hi, info = M.decide(pos, cfg.gates, cfg.radius, in_shelter(snap), bits_of)
        S.nearest, S.nearest_dist = info.scene, info.dist
        if S.veto then                                       -- the veto's spent test needs the unowned units
            for _, g in ipairs(cfg.gates) do if not g.owned then g.bits = bits_of(g) end end
        end
        if lo == nil then S.lo, S.hi = nil, nil; set_window(now, hi); return end   -- hi = reason
    end
    if S.state == "remove_only" then lo = 0 end             -- never a give again this boot
    S.lo, S.hi = lo, hi
    local kind, n, target = nil, 0, nil
    if qty < lo then kind, n, target = "give", lo - qty, lo
    elseif qty > hi then kind, n, target = "remove", qty - hi, hi end
    if S.reconcile_from ~= nil then
        S.totals.reconciles = S.totals.reconciles + 1
        emit({ t = ms(now), kind = "reconcile", action = kind or "none", qty_before = qty, target = target or qty,
               scene = info.active or info.scene, dist = info.dist and round2(info.dist) or nil,
               reason = S.reconcile_from })
        S.reconcile_from = nil
    end
    if kind == nil then set_window(now, "ok"); return end
    if S.action_t ~= nil and now >= S.action_t and now - S.action_t < ACTION_GAP_S then
        set_window(now, "action_gap"); return
    end
    act(now, inv, kind, qty, n, target, info)
end

-- Entry frame poll (after build_snapshot). snap = this poll's snapshot.
function M.poll(snap)
    if not armed() then return S.state end
    local ok, e = pcall(function()
        local now = clock()
        S.totals.polls = S.totals.polls + 1
        if S.scope_n > 0 then prune(now) end                  -- scopes whose POST never came (age only)
        if S.veto_pending > 0 and S.pending_t ~= nil and (now < S.pending_t or now - S.pending_t > PENDING_LOST_S) then
            S.veto_pending, S.fb_mark = 0, nil                -- a mark whose POST never came
            S.totals.pending_resets = S.totals.pending_resets + 1
        end
        S.sim = M.sim_state(snap)
        local why = nil
        local gok, g = pcall(rawget, _G, AP_GRANT_FLAG_KEY)
        if not gok or g ~= nil then why = "own_delivery"
        elseif S.sim ~= false then why = (S.sim == true) and "in_sim" or "sim_unknown"
        else
            local pok, why2 = gameplay(snap)
            if not pok then why = why2 end
        end
        if why ~= nil then
            local gm = type(snap) == "table" and snap.game_mode or nil
            local reset = LOAD_REASONS[why] == true
                or (why == "not_playable" and not (type(gm) == "table" and gm.current_phase == PHASE_PLAY))
            unstable(now, why, reset)                         -- phase 20 + not playable = dialog / mini-demo: kept
            return
        end
        if S.stable_since == nil then S.stable_since = now end
        if S.work_t ~= nil and now >= S.work_t and now - S.work_t < POLL_PERIOD then return end
        S.work_t = now
        S.totals.ticks = S.totals.ticks + 1
        work(now, snap)
    end)
    if not ok then
        S.totals.errors = S.totals.errors + 1
        S.last_error = short("poll", e)
    end
    return S.state
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block(boot_id)
    if not S.enabled then return nil end
    local events, freezes, gates = {}, {}, {}
    for i, ev in ipairs(S.ring) do events[i] = ev end
    for i, fz in ipairs(S.freezes) do freezes[i] = fz end
    local cfg = S.cfg or S.vcfg
    if cfg ~= nil then
        for i, g in ipairs(cfg.gates) do
            gates[i] = { __order = GATE_ORDER, scene = g.scene, unit = g.unit, owned = g.owned,
                         dist = g.dist and round2(g.dist) or nil, bits = g.bits }
        end
    end
    local pins = { __object = true }
    for k, v in pairs(S.pins) do pins[k] = v end
    local totals = { __order = TOTALS }
    for _, k in ipairs(TOTALS) do totals[k] = S.totals[k] end
    local pos = S.pos and { round2(S.pos[1]), round2(S.pos[2]), round2(S.pos[3]) } or nil
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, state = S.state,
             blocker = S.blocker, mode = S.mode, mode_why = S.mode_why, veto = S.veto,
             boot_id = type(boot_id) == "string" and boot_id or nil, pins = pins,
             go_name = S.go_name_ok, keys_error = S.keys_error, radius_m = S.cfg and S.cfg.radius or nil,
             gates = gates, counts = S.counts, window = S.window, sim = S.sim, qty = S.qty, target_lo = S.lo,
             target_hi = S.hi, nearest = S.nearest, nearest_dist = S.nearest_dist and round2(S.nearest_dist) or nil,
             pos = pos, near_gate = S.near_any, last_veto = S.last_veto, actions = S.actions, totals = totals,
             last_error = S.last_error, next_seq = S.seq, truncated = S.truncated, events = events,
             freezes = freezes }
end

M._internals = {
    SCHEMA = SCHEMA, BLOCK_SCHEMA = BLOCK_SCHEMA, KEYS_PATH = KEYS_PATH, KEY_ID = KEY_ID, SPENT_BIT = SPENT_BIT,
    METHODS = METHODS, FIELDS = FIELDS, HYST_M = HYST_M, SETTLE_S = SETTLE_S, TRIGGER_FREEZE_S = TRIGGER_FREEZE_S,
    CONSUME_FREEZE_S = CONSUME_FREEZE_S, POLL_PERIOD = POLL_PERIOD, ACTION_GAP_S = ACTION_GAP_S, FLAP_N = FLAP_N,
    SIM_SUB_MODE = SIM_SUB_MODE, SIM_SENTINEL = SIM_SENTINEL, SHELTER_SCENE = SHELTER_SCENE,
    AP_GRANT_FLAG_KEY = AP_GRANT_FLAG_KEY, band = band, VETO_INTERACT = VETO_INTERACT, QTY_PIN = QTY_PIN,
    SCOPE_STALE_S = SCOPE_STALE_S, VETO_POS_M = VETO_POS_M,
    scope_depth = function() return S.scope_n end,
    veto_pending = function() return S.veto_pending end,
    env = function(e) S.env = type(e) == "table" and e or {} end,
}

return M
