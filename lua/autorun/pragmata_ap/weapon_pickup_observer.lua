-- pragmata_ap.weapon_pickup_observer: optional observation of weapon world pickups (weapon rack props sm90_112_NN) plus
-- two log-only inventory hooks. Off by default. It also hosts the rack suppression, replacement and display, the drop
-- rule and the native dispenser drop, each behind its own default-off flag.
-- Called by observer.lua (block, sample_context) and the entry; hands its reads and event ring to rack_display.lua and
-- owns the one pickDropItem hook, which asks reward_gate.lua after the rack logic. Output: observer.json block
-- weapon_pickups (schema pragmata.weapon_pickups/1; parser bridge/weapon_pickups.py).
-- Safety: zero hooks and reads while off; install only on the build whose code pointers match the pins and whose
-- methods pass the metadata check. PRE returns CALL_ORIGINAL and POST returns retval unchanged, except the flagged rack
-- suppression (SKIP_ORIGINAL) and replacement (verified field writes). Every body runs under pcall; an error disables
-- recording.

local reflect = require("pragmata_ap.reflect")
-- One table (this chunk is close to Lua's 200-locals limit): gate module, latched flag, PRE branch (defined below).
local RG = { mod = nil, on = false, pick = nil }
do
    local gok, g = pcall(require, "pragmata_ap.reward_gate")
    if gok and type(g) == "table" then RG.mod = g end
end
-- Primary weapon block (reward_gate.primary_block = runner key primary_weapon_block; Pulse Carbine only): the primary
-- counts as owned for the rack rules when the key says false (not pooled, or AP-received) -> vanilla racks. Otherwise
-- the 0x80 read decides (an AP unlock-only never sets 0x80, so it stays suppressed while pooled).
RG.prim_owned = function(id)
    local g = RG.mod
    if g == nil or type(g.primary_block) ~= "function" then return false end
    local ok, v = pcall(g.primary_block, id)
    return ok and v == false
end
-- Drop rule + sim vanilla (one table: locals limit). on = WEAPON_DROP_RULE_ENABLED (needs the rack suppression flag):
-- a pickDropItem weapon W taken from an app.DropWeaponContainerObject (the boss arenas use sm90_202_00 / sm75_117_10
-- respawning supply dispensers, not sm90_112 racks) follows the rack rule: owned -> vanilla, unowned -> an owned O of
-- its category (replacement flag), else suppressed; never inside a training sim. The take is marked by a second hook
-- on the pinned DropItemContainerObject.acquireItems (PRE marks a DropWeaponContainerObject take, POST clears it),
-- so no time window is needed. Decisions go to rack_suppress.drop_rule, never into rack_suppress.decisions (the
-- runner matches those for rack placeholders). simv = WEAPON_SIM_VANILLA_ENABLED: racks and rack_display stay vanilla
-- inside a training sim; sim = the entry's per-poll sim state (note_snapshot).
--   * Ownership (DR.own): primary weapon block false, the guard's sticky owned / AP-received set
--     (weapon_state_guard.owned) or WeaponManager.isUnlockWeapon true = owned; isUnlockWeapon false = unowned;
--     anything else = unknown. The unit bit 0x80 alone never decides (the guard may have cleared it for owned
--     weapons). isUnlockWeapon is verified whenever the rack suppression flag is on (DR.verify_unlock).
--   * Drop consume (CONSUME_MODE, drop rule only): a suppressed DropWeaponContainerObject take destroys that drop's
--     GameObject in the acquireItems POST (via.GameObject.destroy, reflection-verified); otherwise a skipped drop
--     stays pickable with its "New <weapon>" prompt. Unverified or unreadable -> the drop stays.
local DR = { on = false, simv = false, sim = nil, state = "off", blocker = nil, cur = nil, unlock_md = nil, sdk = nil,
             log = {}, n = 0, dropped = 0, TYPE = "app.DropWeaponContainerObject", WM = "app.WeaponManager",
             SIM_SUB_MODE = 350128738, SIM_SCENES = { [1130435072] = true, [2900392339] = true }, CAP = 32,
             SIM_SENTINEL = 2870192522, SIM_MAX_RES = 4,        -- bridge/training_sim.py sim sandbox inventory
             CONSUME_MODE = "armed", cons = "off", destroy_md = nil, destroy_static = false, GO = "via.GameObject",
             ORDER = { "weapon_id", "skipped", "reason", "game_timestamp", "replaced_with", "replace_reason",
                       "bullets_in", "bullets_out", "full_ammo", "native", "consume" },
             BLOCK_ORDER = { "enabled", "state", "blocker", "sim_vanilla", "sim", "consume", "decisions", "dropped" } }
-- Native dispenser drop (one table: locals limit). on = WEAPON_DROP_NATIVE_ENABLED (needs the drop rule armed and the
-- rack display flags). app.sm90_202_00PropDriver.requestItemDrop() calls ItemManager.requestDropItemAndGetItemBackup
-- (via.Position, via.Quaternion, AcquisitionItemInfo, RequestDropItemOptions) with a new AcquisitionItemInfo of its
-- weapon W per request (_WeaponInfo._ID = _ItemQuantityInfo._ID = W); the drop built from it is W's catalog prefab.
-- The dispensers request on several worker threads, so the scope is keyed by the hook's thread context (args[1]),
-- closed by requestItemDrop's POST (hook storage) and consumed one-shot by the request PRE. Inside it, an unowned
-- pooled W with an owned O of its category (rack_display.choose seeded per dispenser = the rack rule; ammo is no
-- criterion) gets that arg rewritten W -> O (rr_try's verified field writes + RRC.qty_align, all read back; any
-- failure restores W): the game spawns a native O drop, whose take is an owned-O pickDropItem (drop rule:
-- already_owned = vanilla). Owned, story, sim, unknown, no O, unverified or outside a dispenser -> the W drop and the
-- take-time rule (replace, or suppress + consume).
-- Sector 4: app.sm75_117_10PropDriver.onUpdate() calls the same request once per _DropItemList entry (a weapon, or
-- the hacking-node slot = acq without a weapon id, ignored by ND.decide), so the decision uses the requested weapon
-- (e.drv = "sm75"). Its scope is opened by onUpdate PRE and closed by its POST (ND.s75, one reused entry per game
-- thread, never freed).
-- onUpdate runs every frame for every loaded sm75 dispenser, so PRE does only to_int64(args[1]), clock(),
-- get_hook_storage and five field writes on the reused entry: no allocation, no managed-object or game call (the
-- driver object is resolved lazily, only inside an actual request). POST is one storage read plus one field write.
local ND = { on = false, state = "off", blocker = nil, sdk = nil, core_t = nil,
             scope = {}, ns = 0, SCOPE_MAX = 0.5, SCOPE_CAP = 32, seen = {}, seen_i = 0, SEEN_CAP = 16,
             warm = false, warm_n = 0, WARM_MAX = 20,
             s75 = {}, s75n = 0, sm75 = "off",  -- sector 4 scope entries (per thread) + hook state
             DISP75 = "app.sm75_117_10PropDriver", DISP75_SIG = "onUpdate()", DISP75_FN = 0x14471DA40,
             log = {}, n = 0, dropped = 0, CAP = 32,
             c = { dispenser_calls = 0, scoped = 0, no_scope = 0, stale = 0, rewritten = 0,
                   vanilla = 0, errors = 0, reused_seen = 0, calls75 = 0, scoped75 = 0 },
             DISP = "app.sm90_202_00PropDriver", DISP_SIG = "requestItemDrop()", DISP_FN = 0x145E2A730,
             IM = "app.ItemManager", REQ_NAME = "requestDropItemAndGetItemBackup", REQ_FN = 0x1407D7250,
             REQ_SIG = "requestDropItemAndGetItemBackup(via.Position, via.Quaternion, app.AcquisitionItemInfo, "
                       .. "app.ItemManager.RequestDropItemOptions)",
             REQ_PARAMS = { { exact = "via.Position" }, { exact = "via.Quaternion" },
                            { exact = "app.AcquisitionItemInfo", object = true },
                            { pattern = "^app%.ItemManager[%./]RequestDropItemOptions$" } },
             REQ_RET = "app.ItemBackup", CORE_TYPE = "app.PropCore",
             ORDER = { "weapon_id", "reason", "replaced_with", "pick", "seed", "bullets_in", "bullets_out",
                       "game_timestamp", "driver" },
             COUNT_ORDER = { "dispenser_calls", "scoped", "no_scope", "stale", "rewritten", "vanilla",
                             "errors", "reused_seen", "calls75", "scoped75" },
             BLOCK_ORDER = { "enabled", "state", "blocker", "sm75", "counts", "decisions", "dropped" },
             DR_ORDER = { "enabled", "state", "blocker", "sim_vanilla", "sim", "consume", "decisions", "dropped",
                          "native" } }

local M = {}

local SCHEMA         = "pragmata.weapon_pickups/1"
local RING_CAP       = 64
local RATE_MAX       = 8       -- max recorded events per RATE_WINDOW, per method
local RATE_WINDOW    = 1.0     -- seconds
local SCENE_HASH_CAP = 64
local MAX_COORD      = 1e6  -- same bound as bridge/weapon_pickups.py
local MAX_ERROR_LEN  = 120
local UINT32_MAX     = 4294967295
local TWO32          = 4294967296
local INT32_MIN, INT32_MAX = -2147483648, 2147483647
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"

-- Build pin (same value as acquisition_observer.lua / popup_capture_observer.lua).
local PIN = { type_name = "app.DropItemContainerObject", name = "acquireItems",
              sig = "acquireItems()", params = {} }
local PINNED_BUILD_CODE_POINTER = 0x1401B6E40

local RACK_TYPE = "app.sm90_112PropDriver"
local INVENTORY_TYPE = "app.InventoryManager"

-- params: { exact = <full name> } or { pattern = <lua pattern> } (nested types);
-- object = true marks a reference-type param that may be converted and read.
local TARGETS = {
    { kind = "rack_get", type_name = RACK_TYPE, name = "onTriggerEvent",
      sig = "onTriggerEvent(app.InteractTrigger)",
      params = { { exact = "app.InteractTrigger", object = true } }, post = true },
    { kind = "pick_drop_item", type_name = INVENTORY_TYPE, name = "pickDropItem",
      sig = "pickDropItem(app.AcquisitionItemInfo, app.InventoryManager.PickDropItemArgs)",
      params = { { exact = "app.AcquisitionItemInfo", object = true },
                 { pattern = "^app%.InventoryManager[%./]PickDropItemArgs$" } } },
    { kind = "acquire_weapon_item", type_name = INVENTORY_TYPE, name = "acquireWeaponItem",
      sig =
          "acquireWeaponItem(app.WeaponItemInfo, System.Action`1<app.WeaponItemInfo>, app.InventoryManager.AcquireItemOptions)",
      params = { { exact = "app.WeaponItemInfo", object = true },
                 { exact = "System.Action`1<app.WeaponItemInfo>" },
                 { pattern = "^app%.InventoryManager[%./]AcquireItemOptions$" } } },
}
for _, t in ipairs(TARGETS) do t.method = t.type_name .. "." .. t.name end

-- Getters (resolved at install; each metadata-checked: non-static, zero/one arg).
local GETTERS = {
    driver_go = { type_name = "app.DriverBase", sig = "get_GameObject()", name = "get_GameObject",
                  params = {}, declaring = "app.DriverBase" },
    comp_go   = { type_name = "via.Component", sig = "get_GameObject()", name = "get_GameObject", params = {} },
    go_tr     = { type_name = "via.GameObject", sig = "get_Transform()", name = "get_Transform", params = {} },
    tr_pos    = { type_name = "via.Transform", sig = "get_Position()", name = "get_Position", params = {} },
    go_comp   = { type_name = "via.GameObject", sig = "getComponent(System.Type)", name = "getComponent",
                  params = { { exact = "System.Type" } } },
    tr_parent = { type_name = "via.Transform", sig = "get_Parent()", name = "get_Parent", params = {} },
}
local SPAWN_TYPE         = "app.PropSpawnParam"
local SPAWN_PARENT_DEPTH = 2
local GUID_PATTERN = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local ZERO_GUID    = "00000000-0000-0000-0000-000000000000"

local EVENT_ORDER = { "wseq", "kind", "method", "weapon_id", "config_trigger_hash", "trigger_hash",
                      "is_get_before", "is_get_after", "position", "position_source", "spawn_id",
                      "object_type", "arg_type", "ap_grant_flag", "game_timestamp", "phase",
                      "is_playable", "scene_hashes" }
local BLOCK_ORDER = { "schema", "enabled", "known", "state", "blocker", "truncated", "boot_id",
                      "next_wseq", "dropped", "hooks", "position_ready", "spawn_id_ready",
                      "spawn_read_errors", "last_error", "events" }
local HOOK_ORDER = {}
for i, t in ipairs(TARGETS) do HOOK_ORDER[i] = t.kind end


-- ---------------------------------------------------------------------------
-- Rack suppression (RACK_SUPPRESS_ENABLED in pragmata_ap.lua; default off).
-- With the flag on (and the observer enabled), the pick_drop_item PRE returns SKIP_ORIGINAL only when all hold:
-- a weapon drop (_WeaponInfo), a rack take in flight, id not owned (DR.own: isUnlockWeapon / the guard's sticky
-- owned + AP-received set, never the unit 0x80 bit alone; unknown -> no skip), not our own grant (AP_GRANT_FLAG_KEY),
-- and the rack is not on the story exclusion list. Anything unsure = vanilla. Never calls an acquire path, never
-- writes a field (a missing _IsGet flip is only logged).
-- Weapon ids whose racks are never suppressed (tutorial gating: Shockwave Gun / Stasis Net;
-- 3516715133 = unresolved DLC/cutscene weapon). Data-driven: override via configure_rack_suppress{...}.
local DEFAULT_EXCLUDED_WEAPON_IDS = { 163051433, 2427932221, 3516715133 }
-- RACK_STORY_WEAPONS_RANDOMIZED (configure opts story_weapons_randomized = true, default off): Shockwave Gun and
-- Stasis Net leave the exclusion list (their unowned racks then take the replace -> suppress path). The DLC
-- weapon is always excluded, whatever the list says.
local STORY_WEAPON_IDS = { 163051433, 2427932221 }
local RS_ALWAYS_EXCLUDED = { [3516715133] = true }
local RS_LOG_CAP = 32
local RS_INFLIGHT_MAX_AGE = 2.0    -- s; a rack take older than this is not "in flight"
local _rs_enabled = false
local _rs_excl_weapons = {}
local _rs_excl_spawns = {}
local _rs_owned_provider = nil     -- function(weapon_id) -> true | false | nil(unknown)
local _rs_log, _rs_log_n, _rs_dropped = {}, 0, 0
local _rs_inflight = nil           -- { weapon_id, spawn_id, t, this, skipped }
local RS_ENTRY_ORDER = { "weapon_id", "rack_weapon_id", "spawn_id", "skipped", "reason", "game_timestamp" }
local RS_BLOCK_ORDER = { "enabled", "decisions", "dropped" }
for _, w in ipairs(DEFAULT_EXCLUDED_WEAPON_IDS) do _rs_excl_weapons[w] = true end

-- ---------------------------------------------------------------------------
-- Rack replacement (RACK_REPLACE_ENABLED in pragmata_ap.lua; default off; needs the suppression flag).
-- Where suppression would skip (unowned, non-excluded rack weapon W), the pickDropItem PRE instead rewrites the
-- per-take arg (_WeaponInfo._ID -> O, _RemainingBulletNum -> O's generateNewWeapon default) by field writes on the
-- reflection-verified WeaponItemInfo instance fields (the set__ID / set__RemainingBulletNum "methods" are
-- REFramework.NET proxy accessors, not TDB methods) and lets the original run. O = a candidate gadget that is owned
-- (DR.own) and in a gadget slot (InventoryManager.hasGadgetFromID), so the game's own owned-duplicate path runs
-- (ammo). Anything unverified / no candidate / read-back mismatch / error -> the suppression above (+ bridge
-- placeholder). Never touches _Configure, the rack, its save data or the events.
-- ---------------------------------------------------------------------------
-- Gadget ids proven to work as a replacement (same as the runner's GADGET_WEAPONS); primaries / other categories are
-- never candidates. Lim Cannon 1107688515 is never a replacement (fires Lunafilament, no ammo, no vanilla rack;
-- same as rack_display.NEVER_O). The list matches rack_display's category chooser.
local DEFAULT_REPLACE_CANDIDATE_IDS = { 163051433, 713657173, 860467045, 2427932221, 3183340999,
                                        494541585, 3613536690, 3320209826, 2620883957, 2600790876, 4281100518,
                                            1504483110, 2629333698 }
local RR_NEVER = { [3516715133] = true }   -- unresolved DLC weapon: never a replacement
local RR_ORDER = { "has_gadget", "is_max_bullet", "new_weapon" }
local RR_METHODS = {
    has_gadget  = { type_name = "app.InventoryManager", name = "hasGadgetFromID", arg = "System.UInt32",
                    ret = "System.Boolean" },
    -- pickDropItem with an owned weapon at full ammo drops the item instead of giving it -> skip full ones
    is_max_bullet = { type_name = "app.InventoryManager", name = "isMaxRemainingBulletNum", arg = "System.UInt32",
                      ret = "System.Boolean" },
    new_weapon  = { type_name = "app.AcquisitionItemInfo", name = "generateNewWeapon", arg = "System.UInt32",
                    ret = "app.AcquisitionItemInfo", static = true },
}
-- app.WeaponItemInfo must be a reference type with these non-static instance fields (same check as the grant
-- runner's build_weapon_info); written only on the per-take arg object, only after every check passed.
local RR_WI_TYPE = "app.WeaponItemInfo"
local RR_WI_FIELDS = { { "_ID", "System.UInt32" }, { "_RemainingBulletNum", "System.Int32" } }
local _rr_enabled = false
local _rr_state, _rr_blocker = "off", nil   -- off | armed | unverified
local _rr_md = {}
local _rr_candidates = {}
local _rr_bullets = {}  -- O -> generateNewWeapon(O) _RemainingBulletNum (positive values only, per-weapon constant)
-- A vanilla refill-swap take consumes the rack (_IsGet false -> true); a rewritten take (W -> O) does
-- not (the rack stays: infinite refill + rack/drop flicker). The take POST then marks the rack taken itself (verified
-- GetWeaponPropData._IsGet field write; _IsDirty too when verified) -- only after our own W -> O rewrite or a native O
-- take of an as-owned rack, never after a suppressed / vanilla / own-grant take.
local GWP_TYPE = "app.structure.GetWeaponPropData"
local _rr_consume, _rr_dirty = false, false
-- The take body inside onTriggerEvent consumes the rack itself after pickDropItem returns, unless a managed
-- exception is pending (our hook POSTs still run). A rewritten take (wi._ID = O) raised one: the pickDropItem weapon
-- lambda compares the leftover weapon id with the arg's inline _ItemQuantityInfo._ID (still W) and on a mismatch looks
-- W up in the player's weapon list (Enumerable.First) -> W unowned -> exception -> onTriggerEvent returns before its
-- consume (_IsGet, _BooleanSwitcStatusHandle._IsOn, take effect). Native piece: RRC.qty_align also rewrites that
-- inline id W -> O, so the take is a vanilla owned-O take and the driver consumes; its onUpdate then hides the rack
-- (polls _BooleanSwitcStatusHandle._IsOn). Hide piece (fallback when _IsGet still reads false): consumed_by_mod also
-- sets _IsOn (+_IsDirty) so the driver's own hide runs. Each piece needs the exact declared layout (type, non-static,
-- get_offset_from_base). One table (this chunk is close to Lua's 200-locals limit): constants, piece states
-- ("armed" | blocker | "off"), take_fn (onTriggerEvent code pointer: evidence only), the piece functions (defined
-- below) and the bullet defaults (BULLET_DEFAULTS / bullets).
local RRC = { ACQ = "app.AcquisitionItemInfo", QTY = "app.ItemQuantityInfo", BSD = "app.structure.BooleanSwitchData",
              qty = "off", hide = "off", hide_dirty = false, take_fn = nil }
RRC.QTY_LAYOUT = { { RRC.ACQ, "_ItemQuantityInfo", RRC.QTY, 0x20 }, { RRC.QTY, "_ID", "System.UInt32", 0x10 } }
RRC.QTY_VT = { [RRC.ACQ] = false, [RRC.QTY] = true }
RRC.HIDE_LAYOUT = { { RACK_TYPE, "_StatusHandle", GWP_TYPE, 0x50 },
                    { RACK_TYPE, "_BooleanSwitcStatusHandle", RRC.BSD, 0x58 },
                    { GWP_TYPE, "_IsGet", "System.Boolean", 0x20 }, { RRC.BSD, "_IsOn", "System.Boolean", 0x20 } }
RRC.HIDE_VT = { [RRC.BSD] = false }
RRC.DIRTY_LAYOUT = { { RRC.BSD, "_IsDirty", "System.Boolean", 0x18 } }
for i, w in ipairs(DEFAULT_REPLACE_CANDIDATE_IDS) do _rr_candidates[i] = w end
local RS_ENTRY_ORDER_RR = { "weapon_id", "rack_weapon_id", "spawn_id", "skipped", "reason", "game_timestamp",
                            "replaced_with", "replace_reason", "bullets_in", "bullets_out", "acq_item_id", "full_ammo",
                            "native" }
local RS_BLOCK_ORDER_RR = { "enabled", "decisions", "dropped", "replace" }
local RR_STATE_ORDER = { "enabled", "state", "blocker", "candidates", "consume", "native", "hide", "take_fn" }

-- ---------------------------------------------------------------------------
-- Rack display "as owned" (RACK_DISPLAY_AS_OWNED_ENABLED in pragmata_ap.lua; default off; needs the suppression and
-- replacement flags; module pragmata_ap/rack_display.lua, required only when the flag is on). On: (a) the replacement
-- candidate becomes the player's unlocked weapon of W's category (slotted first, else any unlocked; a slotted O at
-- full ammo -> suppression); (b) rack_display rewrites each unowned-W rack instance to O inside its own verified
-- isInteractable hook and emits rack_inspect events (committed into this module's ring); (c) a take of a rack whose
-- instance shows O and whose arg already carries O ("as_owned_native") stays vanilla, except a slotted O at full ammo
-- -> skip (the glitch-drop case). Flag off: none of this runs and the block is byte-identical.
-- ---------------------------------------------------------------------------
local _rd_enabled = false
local _rd_opts = nil
local _rd = nil                            -- the rack_display module (flag on only)
local RS_ENTRY_ORDER_RD = { "weapon_id", "rack_weapon_id", "spawn_id", "skipped", "reason", "game_timestamp",
                            "replaced_with", "replace_reason", "bullets_in", "bullets_out", "acq_item_id", "full_ammo",
                            "shown_as", "pick", "native" }
local RS_BLOCK_ORDER_RD = { "enabled", "decisions", "dropped", "replace", "display" }

-- ---------------------------------------------------------------------------
-- State
-- ---------------------------------------------------------------------------
local _enabled = false
local _state = "off"        -- off | pending | armed | partial | failed | faulted
local _blocker = nil
local _attempted = false
local _faulted = false
local _last_error = nil
local _hooks = {}           -- kind -> armed | unverified | hook_failed (nil = pending/off)
local _skip = {}            -- kind -> { [param index] = true } (not a verified reference type)
local _md = {}              -- getter name -> method definition (nil = unresolved)
local _systype = nil        -- System.Type of app.PropSpawnParam (nil = spawn read off)
local _call_original = nil
local _thread = nil         -- REFramework `thread` (per-invocation hook storage)
local _slot = nil           -- fallback pre->post stash when hook storage is unavailable
local _ring = {}
local _count = 0
local _next_wseq = 0
local _truncated = false
local _dropped = 0
local _spawn_read_errors = 0
local _rate = {}            -- kind -> { ts = {}, i = 1 }
local _own_boot_id = nil
local _ctx_scene = {}
local _ctx_phase = nil
local _ctx_playable = nil

for _, t in ipairs(TARGETS) do _rate[t.kind] = { ts = {}, i = 1 } end

local util = require("pragmata_ap.util")
local clock = util.clock

local function fault(where, err)
    _faulted = true
    _state = "faulted"
    _blocker = where
    local ok, msg = pcall(function()
        local s = where .. (err ~= nil and (": " .. tostring(err)) or "")
        return string.sub((string.gsub(s, "[%c\127]", " ")), 1, MAX_ERROR_LEN)
    end)
    _last_error = ok and msg or where
end

function M.set_enabled(on)
    _enabled = (on == true)
    if _enabled and _state == "off" then _state = "pending" end
    return _enabled
end

function M.enabled()
    return _enabled
end

-- opts (all optional): excluded_weapon_ids = {uint32,...} and excluded_spawn_ids = {"guid",...} REPLACE the
-- default lists; owned_provider = function(weapon_id) -> true|false|nil; story_weapons_randomized = true removes
-- Shockwave Gun / Stasis Net from the (resulting) weapon exclusion list. Not a set_* name on purpose.
function M.configure_rack_suppress(on, opts)
    _rs_enabled = (on == true)
    if type(opts) == "table" then
        if type(opts.excluded_weapon_ids) == "table" then
            _rs_excl_weapons = {}
            for _, w in ipairs(opts.excluded_weapon_ids) do _rs_excl_weapons[w] = true end
        end
        if type(opts.excluded_spawn_ids) == "table" then
            _rs_excl_spawns = {}
            for _, g in ipairs(opts.excluded_spawn_ids) do _rs_excl_spawns[string.lower(tostring(g))] = true end
        end
        if type(opts.owned_provider) == "function" then _rs_owned_provider = opts.owned_provider end
        if opts.story_weapons_randomized == true then
            for _, w in ipairs(STORY_WEAPON_IDS) do _rs_excl_weapons[w] = nil end
        end
    end
    return _rs_enabled
end

-- Rack replacement (effective only with the suppression flag; call before try_install: the methods are
-- verified once at install). opts.candidate_ids = {uint32,...} REPLACES the default candidate order.
function M.configure_rack_replace(on, opts)
    _rr_enabled = (on == true)
    if type(opts) == "table" and type(opts.candidate_ids) == "table" then
        _rr_candidates = {}
        for _, w in ipairs(opts.candidate_ids) do
            if type(w) == "number" and w == math.floor(w) and w > 0 and w <= UINT32_MAX and not RR_NEVER[w] then
                _rr_candidates[#_rr_candidates + 1] = w
            end
        end
    end
    return _rr_enabled
end

-- Rack display "as owned" (effective only with suppression + replacement; call before try_install). opts (optional):
-- mesh_swap = false keeps the vanilla model, block_full = false never blocks a full-ammo interaction.
function M.configure_rack_display(on, opts)
    _rd_enabled = (on == true)
    if _rd_enabled then
        _rd_opts = type(opts) == "table" and opts or {}
        if _rd == nil then
            local ok, mod = pcall(require, "pragmata_ap.rack_display")
            if ok and type(mod) == "table" then _rd = mod end
        end
    end
    return _rd_enabled
end

function M.rack_display_enabled()
    return _rd_enabled and _rr_enabled and _rs_enabled
end

-- Drop rule and sim vanilla flags (see DR at the top; call before try_install). Both default off.
function M.configure_drop_rule(on)
    DR.on = (on == true)
    DR.state, DR.blocker = DR.on and "pending" or "off", nil
    return DR.on
end

function M.configure_sim_vanilla(on)
    DR.simv = (on == true)
    return DR.simv
end

-- Native dispenser drop (ND at the top; call before try_install). Default off.
function M.configure_drop_native(on)
    ND.on = (on == true)
    ND.state, ND.blocker = ND.on and "pending" or "off", nil
    return ND.on
end

-- The per-poll view of the AP marker overlays (rack_display, reward_gate node markers), from plain snapshot data (no
-- game call), so markers are not drawn over menus or in the wrong scene. A new table per poll (consumers detect a
-- fresh view by identity):
--   sim     = this poll's training-sim state is true;
--   busy    = a menu / pause / non-gameplay state: warp_state pause list non-empty (the pause menu adds an entry),
--             game_mode not InGamePlay (phase 20) / not playable / a mode transition requested, scene transitioning,
--             world not loaded. Unknown fields never set busy;
--   scenes  = set of scene.current_hashes (area scene ids, e.g. 3062156525 = st13_100 Shelter); nil = unknown;
--   settled = the scene list is known non-empty (or unknown) and not transitioning: instances may be bound to it.
local MV_PHASE_PLAY = 20  -- app.InGameMode.InGameModePhase InGamePlay (same as red_gate_sync PHASE_PLAY)
function M.marker_view_of(snap, sim)
    local v = { sim = sim == true, busy = false, scenes = nil, settled = true }
    if type(snap) ~= "table" then return v end
    local sc = snap.scene
    if type(sc) == "table" then
        if type(sc.current_hashes) == "table" then
            local set, n = {}, 0
            for _, h in ipairs(sc.current_hashes) do
                if type(h) == "number" then set[h] = true; n = n + 1 end
            end
            v.scenes = set
            if n == 0 then v.settled = false end
        end
        if sc.transitioning == true then v.busy, v.settled = true, false end
    end
    local rd = snap.readiness
    if type(rd) == "table" and rd.world_loaded == false then v.busy, v.settled = true, false end
    local gm = snap.game_mode
    if type(gm) == "table" and gm.status == "ok" and (gm.is_in_gameplay == false or gm.is_playable == false
            or gm.is_mode_transition_requested == true
            or (type(gm.current_phase) == "number" and gm.current_phase ~= MV_PHASE_PLAY)) then
        v.busy = true
    end
    local ws = snap.warp_state
    local pz = type(ws) == "table" and ws.pause or nil
    if type(pz) == "table" and pz.known == true and type(pz.list_count) == "number" and pz.list_count > 0 then
        v.busy = true
    end
    return v
end

-- Entry, once per poll: the snapshot's training-sim state (bridge/training_sim.py signals: campaign sub-mode 350128738,
-- or a known sim stage scene). true | false (campaign_state known, other sub-mode) | nil (unknown). Plain data only.
function M.note_snapshot(snap)
    local sim = nil
    local cs = type(snap) == "table" and snap.campaign_state or nil
    if type(cs) == "table" and cs.known == true and type(cs.fields) == "table"
            and type(cs.fields.sub_mode_hash) == "number" then
        sim = cs.fields.sub_mode_hash == DR.SIM_SUB_MODE
    end
    local sc = type(snap) == "table" and snap.scene or nil
    if sim ~= true and type(sc) == "table" and type(sc.current_hashes) == "table" then
        for _, h in ipairs(sc.current_hashes) do if DR.SIM_SCENES[h] then sim = true end end
    end
    local inv = type(snap) == "table" and snap.inventory or nil  -- sim-entry frames before sub_mode switches
    if sim ~= true and type(inv) == "table" and inv.known == true and type(inv.resources) == "table"
            and #inv.resources > 0 and #inv.resources <= DR.SIM_MAX_RES then
        for _, r in ipairs(inv.resources) do
            if type(r) == "table" and r.id == DR.SIM_SENTINEL then sim = true end
        end
    end
    DR.sim = sim
    if _rd ~= nil and type(_rd.note_sim) == "function" then pcall(_rd.note_sim, sim) end  -- sim markers off
    local vok, view = pcall(M.marker_view_of, snap, sim)  -- scene / menu scope of the AP markers
    DR.view = vok and view or nil
    if DR.view ~= nil and _rd ~= nil and type(_rd.note_view) == "function" then pcall(_rd.note_view, DR.view) end
    if ND.state == "armed" and not ND.warm then pcall(ND.prewarm) end  -- main-thread bullets cache
    return sim
end

-- The last note_snapshot sim state (true | false | nil) for other modules (e.g. reward_gate's node rules). Plain data.
function M.training_sim() return DR.sim end

-- The last note_snapshot marker view (M.marker_view_of; nil before the first poll) for reward_gate's node markers.
function M.marker_view() return DR.view end

function M.install_attempted()
    return _attempted
end

-- ---------------------------------------------------------------------------
-- Install
-- ---------------------------------------------------------------------------
local full_name = util.full_name

-- Runtime type full name (bounded to the parser's 128 chars), nil when unreadable.
local function runtime_type(obj)
    if obj == nil then return nil end
    local ok, td = pcall(function() return obj:get_type_definition() end)
    if not ok then return nil end
    local n = full_name(td)
    if n == nil or n == "" then return nil end
    return string.sub(n, 1, 128)
end

local function resolve_method(sdk_, type_name, sig, name)
    local ok, td = pcall(sdk_.find_type_definition, type_name)
    if not ok or td == nil then return nil end
    local md = nil
    if sig ~= nil then
        local ok2, m = pcall(function() return td:get_method(sig) end)
        if ok2 then md = m end
    end
    if md == nil then
        local ok3, m = pcall(function() return td:get_method(name) end)
        if ok3 then md = m end
    end
    return md
end

local function param_matches(name, spec)
    if type(name) ~= "string" then return false end
    if spec.any ~= nil then
        for _, n in ipairs(spec.any) do if name == n then return true end end
        return false
    end
    if spec.exact ~= nil then return name == spec.exact end
    return string.find(name, spec.pattern) ~= nil
end

-- Non-static, exact arity + ordered param types, exact declaring type (when
-- `declaring` is given); fails closed. Object params whose is_value_type() is not
-- exactly false are returned in `skipped` (never converted at fire time).
local function method_ok(md, params, declaring, static, declaring_pat)
    local skipped = {}
    local ok, good = pcall(function()
        if md:is_static() ~= (static == true) then return false end
        if md:get_num_params() ~= #params then return false end
        local pts = md:get_param_types()
        for i, spec in ipairs(params) do
            if not param_matches(full_name(pts and pts[i]), spec) then return false end
            if spec.object then
                local vok, vt = pcall(function() return pts[i]:is_value_type() end)
                if not (vok and vt == false) then skipped[i] = true end
            end
        end
        if declaring_pat ~= nil then
            local dn = full_name(md:get_declaring_type())
            return dn ~= nil and string.find(dn, declaring_pat) ~= nil
        end
        if declaring == nil then return true end
        return full_name(md:get_declaring_type()) == declaring
    end)
    return ok and good == true, skipped
end

local function pin_ok(sdk_, md)
    local ok, addr = pcall(function() return sdk_.to_int64(md:get_function()) end)
    return ok and type(addr) == "number" and addr == PINNED_BUILD_CODE_POINTER
end

-- Declared-layout check for one consume piece: every { type, field, field type, offset } must resolve with that exact
-- field type, non-static, at exactly that REField:get_offset_from_base (the offset the disassembly reads), and each
-- type named in vt must report is_value_type() == vt[type]. Any failure or raise = false (that piece stays off).
function RRC.layout_ok(sdk_, layout, vt)
    local ok, good = pcall(function()
        for tn, want in pairs(vt) do
            local td = sdk_.find_type_definition(tn)
            if td == nil or td:is_value_type() ~= want then return false end
        end
        for _, l in ipairs(layout) do
            local td = sdk_.find_type_definition(l[1])
            local f = td and td:get_field(l[2])
            if f == nil or full_name(f:get_type()) ~= l[3] or f:is_static() ~= false
                    or f:get_offset_from_base() ~= l[4] then
                return false
            end
        end
        return true
    end)
    return ok and good == true
end

-- Rack replacement methods: each must resolve on its declaring type with the exact static-ness, one exact
-- primitive param and (when given) the exact return type; then the WeaponItemInfo fields (reference type,
-- exact field types, non-static). One failure = the whole feature unverified. The two consume pieces (native inline-id
-- alignment, fallback hide) are verified separately; a failure disables only that piece.
local function install_replace(sdk_)
    if not (_rs_enabled and _rr_enabled) then return end
    _rr_md = {}
    local ok = pcall(function()
        for _, key in ipairs(RR_ORDER) do
            local r = RR_METHODS[key]
            local md = resolve_method(sdk_, r.type_name, r.name .. "(" .. r.arg .. ")", r.name)
            local good = md ~= nil and method_ok(md, { { exact = r.arg } }, r.type_name, r.static)
            if good and r.ret ~= nil then
                local rok, rn = pcall(function() return full_name(md:get_return_type()) end)
                good = rok and rn == r.ret
            end
            if not good then
                _rr_md, _rr_state, _rr_blocker = {}, "unverified", key
                return
            end
            _rr_md[key] = md
        end
        local td = sdk_.find_type_definition(RR_WI_TYPE)
        local vok, vt = pcall(function() return td:is_value_type() end)
        if td == nil or not vok or vt ~= false then
            _rr_md, _rr_state, _rr_blocker = {}, "unverified", "wi_type"
            return
        end
        for _, spec in ipairs(RR_WI_FIELDS) do
            local fok, good = pcall(function()
                local f = td:get_field(spec[1])
                return f ~= nil and full_name(f:get_type()) == spec[2] and f:is_static() == false
            end)
            if not (fok and good == true) then
                _rr_md, _rr_state, _rr_blocker = {}, "unverified", "wi_field" .. spec[1]
                return
            end
        end
        _rr_state, _rr_blocker = "armed", nil
        local gtd = sdk_.find_type_definition(GWP_TYPE)
        local function bool_field(n)
            local fok, good = pcall(function()
                local f = gtd:get_field(n)
                return f ~= nil and full_name(f:get_type()) == "System.Boolean" and f:is_static() == false
            end)
            return fok and good == true
        end
        local gok, gvt = pcall(function() return gtd:is_value_type() end)
        _rr_consume = gtd ~= nil and gok and gvt == false and bool_field("_IsGet")
        _rr_dirty = _rr_consume and bool_field("_IsDirty")
        RRC.qty = RRC.layout_ok(sdk_, RRC.QTY_LAYOUT, RRC.QTY_VT) and "armed" or "qty_layout"
        if not _rr_consume then RRC.hide = "consume_unverified"
        else RRC.hide = RRC.layout_ok(sdk_, RRC.HIDE_LAYOUT, RRC.HIDE_VT) and "armed" or "hide_layout" end
        RRC.hide_dirty = RRC.hide == "armed" and RRC.layout_ok(sdk_, RRC.DIRTY_LAYOUT, {})
        local tmd = resolve_method(sdk_, RACK_TYPE, "onTriggerEvent(app.InteractTrigger)", "onTriggerEvent")
        local fok, fn = pcall(function() return sdk_.to_int64(tmd:get_function()) end)
        if fok and type(fn) == "number" then RRC.take_fn = fn end
    end)
    if not ok then
        _rr_md, _rr_state, _rr_blocker = {}, "unverified", "install_error"
        RRC.qty, RRC.hide, RRC.hide_dirty = "install_error", "install_error", false
    end
end

local record_pre, finish_rack   -- forward declarations
local rr_try
local install_display

local function storage()
    if _thread ~= nil then
        local ok, st = pcall(_thread.get_hook_storage)
        if ok and type(st) == "table" then return st end
    end
    return nil
end

local function make_pre(sdk_, t)
    local pick = (t.kind == "pick_drop_item")
    return function(args)
        local skip = false
        if _enabled and not _faulted then
            local ok, err = pcall(record_pre, sdk_, t, args)
            if not ok then fault("hook_error", err)
            elseif err == "skip" and _rs_enabled and pick then skip = true end
        end
        -- reward gate (containers): only when the rack logic did not already decide to skip
        if pick and not skip and RG.on then skip = RG.pick(sdk_, t, args) end
        if skip then return sdk_.PreHookResult.SKIP_ORIGINAL end
        return _call_original
    end
end

local function post_identity(retval)
    return retval
end

-- POST of rack_get: commit the stashed event with the re-read _IsGet. Always
-- returns retval unchanged.
local function make_rack_post()
    return function(retval)
        if _enabled and not _faulted then
            local ok, err = pcall(function()
                local entry
                local st = storage()
                if st ~= nil then
                    entry = st.wp_entry
                    st.wp_entry = nil
                else
                    entry, _slot = _slot, nil
                end
                if entry ~= nil then finish_rack(entry) end
            end)
            if not ok then fault("post_error", err) end
        end
        return retval
    end
end

-- POST of pickDropItem (replacement flag only): the original returned (a throw skips the POST) -> mark the in-flight
-- rack this invocation's PRE rewrote (replaced) or let through as the shown O (as_owned_native) as `gave` (consume
-- guard).
local function pick_post_body()
    local st = storage()
    if st ~= nil and st.wp_pick_rack ~= nil then
        st.wp_pick_rack.gave = true
        st.wp_pick_rack = nil
    end
end

local function make_pick_post()
    return function(retval)
        if _enabled and not _faulted then pcall(pick_post_body) end
        return retval
    end
end

-- deps = { sdk = <sdk>, thread = <thread|nil> }. One-shot; never retries.
-- Hooks: rack_get = sm90_112PropDriver.onTriggerEvent PRE/POST (is_get before and after = a take); pick_drop_item and
-- acquire_weapon_item (log-only; ap_grant_flag is true for the session runner's own call); drop_container =
-- DropItemContainerObject.acquireItems PRE/POST (drop rule only); dispenser_request and drop_request (native drop only;
-- may rewrite the request's own AcquisitionItemInfo). ap_grant_flag = rawget(_G,
-- "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__") ~= nil.
-- The only game-method calls are getters (get_GameObject, get_Transform, get_Position, getComponent, get_Parent);
-- everything else is get_field. A per-method rate limit and a bounded ring (RING_CAP) cap the output.
function M.try_install(deps)
    if not _enabled then return M.status() end
    if _attempted then return M.status() end
    _attempted = true
    local ok, err = pcall(function()
        local sdk_ = deps and deps.sdk
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function"
                or type(sdk_.to_managed_object) ~= "function"
                or type(sdk_.to_int64) ~= "function"
                or type(sdk_.find_type_definition) ~= "function" then
            _state, _blocker = "failed", "sdk_unavailable"
            return
        end
        local th = deps.thread
        if type(th) == "table" and type(th.get_hook_storage) == "function" then _thread = th end
        _call_original = sdk_.PreHookResult and sdk_.PreHookResult.CALL_ORIGINAL
        local pmd = resolve_method(sdk_, PIN.type_name, PIN.sig, PIN.name)
        if pmd == nil or not pin_ok(sdk_, pmd) then
            _state, _blocker = "failed", "build_pin_mismatch"
            return
        end
        for key, g in pairs(GETTERS) do
            local md = resolve_method(sdk_, g.type_name, g.sig, g.name)
            if md ~= nil and method_ok(md, g.params, g.declaring) then _md[key] = md end
        end
        if _md.go_comp ~= nil and _md.tr_parent ~= nil and _md.comp_go ~= nil and _md.go_tr ~= nil
                and type(sdk_.typeof) == "function" then
            local tok, st = pcall(sdk_.typeof, SPAWN_TYPE)
            if tok and st ~= nil then _systype = st end
        end
        RG.on = RG.mod ~= nil and RG.mod.wants("containers") == true
        local n = 0
        for _, t in ipairs(TARGETS) do
            local md = resolve_method(sdk_, t.type_name, t.sig, t.name)
            local mok, skipped = false, nil
            if md ~= nil then mok, skipped = method_ok(md, t.params, t.type_name) end
            if not mok then
                _hooks[t.kind] = "unverified"
            else
                _skip[t.kind] = skipped
                local post = (t.post and make_rack_post())
                    or (t.kind == "pick_drop_item" and _rr_enabled and make_pick_post()) or post_identity
                local hok = pcall(sdk_.hook, md, make_pre(sdk_, t), post)
                if hok then
                    _hooks[t.kind] = "armed"; n = n + 1
                else
                    _hooks[t.kind] = "hook_failed"
                end
            end
        end
        install_replace(sdk_)
        if _rd_enabled and _rs_enabled and _rr_enabled then install_display(sdk_) end
        if _rs_enabled then pcall(DR.verify_unlock, sdk_) end  -- rack + drop ownership read
        if DR.on and not pcall(DR.install, sdk_, pmd) then DR.state, DR.blocker = "unverified", "install_error" end
        if ND.on and not pcall(ND.install, sdk_) then ND.state, ND.blocker = "unverified", "install_error" end
        if n == #TARGETS then
            _state, _blocker = "armed", nil
        elseif n > 0 then
            _state, _blocker = "partial", "some_targets_unarmed"
        else
            _state, _blocker = "failed", "no_target_armed"
        end
    end)
    if not ok then fault("install_error", err) end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Hook bodies (run inside make_pre / make_rack_post pcalls)
-- ---------------------------------------------------------------------------
local function rate_ok(kind, now)
    local r = _rate[kind]
    local oldest = r.ts[r.i]
    if oldest ~= nil and (now - oldest) < RATE_WINDOW then return false end
    r.ts[r.i] = now
    r.i = (r.i % RATE_MAX) + 1
    return true
end

local function drop()
    _truncated = true
    _dropped = _dropped + 1
end

local function u32(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    if v >= 0 and v <= UINT32_MAX then return v end
    if v >= INT32_MIN and v < 0 then return v + TWO32 end   -- sign-extended uint read
    return nil
end

local function bool(v)
    if type(v) == "boolean" then return v end
    return nil
end

local function finite(v)
    return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

-- Field read; nil on any failure (never raises).
local field = reflect.field

local function call0(key, obj)
    local md = _md[key]
    if md == nil or obj == nil then return nil end
    local ok, v = pcall(function() return md:call(obj) end)
    if ok then return v end
    return nil
end

-- Converts an object arg (reference type verified at install) to a managed object.
local function object_arg(sdk_, t, args, i)
    local sk = _skip[t.kind]
    if sk ~= nil and sk[i] then return nil end
    local ok, obj = pcall(sdk_.to_managed_object, args[2 + i])
    if ok then return obj end
    return nil
end

-- Reward-gate PRE branch (RG.on only): the AcquisitionItemInfo arg goes to the gate only while its container window
-- is open; any failure = no skip. Never holds the arg beyond this call.
RG.pick = function(sdk_, t, args)
    local g = RG.mod
    if g == nil or not g.container_window_open() then return false end
    local ok, v = pcall(function() return g.pick_pre(object_arg(sdk_, t, args, 1)) end)
    return ok and v == true
end

local function read_position(go)
    local tr = call0("go_tr", go)
    if tr == nil then return nil, nil end
    local v = call0("tr_pos", tr)
    if v == nil then return nil, tr end
    local okx, x = pcall(function() return v.x end)
    local oky, y = pcall(function() return v.y end)
    local okz, z = pcall(function() return v.z end)
    if not (okx and oky and okz and finite(x) and finite(y) and finite(z)) then return nil, tr end
    if math.abs(x) > MAX_COORD or math.abs(y) > MAX_COORD or math.abs(z) > MAX_COORD then return nil, tr end
    return { x, y, z }, tr
end

local function spawn_id_on(go)
    local comp = _md.go_comp:call(go, _systype)
    if comp == nil then return nil, false end
    if runtime_type(comp) ~= SPAWN_TYPE then return nil, false end
    local s = reflect.guid_string(comp:get_field("_ID"))
    if type(s) ~= "string" or s == ZERO_GUID or not string.find(s, GUID_PATTERN) then
        return nil, true
    end
    return string.lower(s), true
end

-- Best effort; never raises. A raise or a PropSpawnParam without a usable _ID bumps
-- _spawn_read_errors ("not found" does not).
local function read_spawn_id(go, tr)
    if _systype == nil or go == nil then return nil end
    local ok, sid, bad = pcall(function()
        local g, t = go, tr
        for depth = 0, SPAWN_PARENT_DEPTH do
            local id, found = spawn_id_on(g)
            if found then return id, id == nil end
            if depth == SPAWN_PARENT_DEPTH then return nil, false end
            if t == nil then t = _md.go_tr:call(g) end
            if t == nil then return nil, false end
            t = _md.tr_parent:call(t)                       -- parent transform
            if t == nil then return nil, false end
            g = _md.comp_go:call(t)                         -- its GameObject
            if g == nil then return nil, false end
        end
        return nil, false
    end)
    if not ok or bad then _spawn_read_errors = _spawn_read_errors + 1 end
    if ok and type(sid) == "string" then return sid end
    return nil
end

local function commit(ev)
    ev.wseq = _next_wseq
    _next_wseq = _next_wseq + 1
    if _count < RING_CAP then
        _count = _count + 1
        _ring[_count] = ev
    else
        for i = 2, _count do _ring[i - 1] = _ring[i] end
        _ring[_count] = ev
    end
end

local function new_event(t, now, this_type)
    return {
        wseq = nil, kind = t.kind, method = t.method, weapon_id = nil,
        config_trigger_hash = nil, trigger_hash = nil, is_get_before = nil, is_get_after = nil,
        position = nil, position_source = nil, spawn_id = nil,
        object_type = this_type, arg_type = nil,
        ap_grant_flag = (rawget(_G, AP_GRANT_FLAG_KEY) ~= nil),
        game_timestamp = math.floor(now * 1000),
        phase = _ctx_phase, is_playable = _ctx_playable,
        scene_hashes = _ctx_scene,      -- immutable per-poll copy, safe to share
        __order = EVENT_ORDER,
    }
end

local function read_is_get(this)
    return bool(field(field(this, "_StatusHandle"), "_IsGet"))
end

-- Rack-suppression decision log (flag ON only; block key `rack_suppress`).
local function rs_record(weapon_id, rack, skipped, reason, now, rr)
    local e = { weapon_id = weapon_id, rack_weapon_id = rack and rack.weapon_id or nil,
                spawn_id = rack and rack.spawn_id or nil, skipped = skipped, reason = reason,
                game_timestamp = math.floor(now * 1000), __order = RS_ENTRY_ORDER }
    if _rr_enabled then          -- replacement flag ON only: extra keys (flag off = the entry above, unchanged)
        e.__order = RS_ENTRY_ORDER_RR
        if rr ~= nil then
            e.replaced_with, e.replace_reason = rr.replaced_with, rr.replace_reason
            e.bullets_in, e.bullets_out, e.acq_item_id = rr.bullets_in, rr.bullets_out, rr.acq_item_id
            e.full_ammo, e.native = rr.full_ammo, rr.native
        end
        if _rd_enabled then      -- display flag ON only: the O the instance showed, the category pick rule
            e.__order = RS_ENTRY_ORDER_RD
            e.shown_as, e.pick = rack and rack.shown or nil, rr and rr.pick or nil
        end
    end
    if _rs_log_n < RS_LOG_CAP then
        _rs_log_n = _rs_log_n + 1
        _rs_log[_rs_log_n] = e
    else
        for i = 2, _rs_log_n do _rs_log[i - 1] = _rs_log[i] end
        _rs_log[_rs_log_n] = e
        _rs_dropped = _rs_dropped + 1
    end
end

local function i32(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    if v >= INT32_MIN and v <= INT32_MAX then return v end
    if v > INT32_MAX and v <= UINT32_MAX then return v - TWO32 end   -- zero-extended int read
    return nil
end

-- The only field write in this module: a verified WeaponItemInfo instance field on the per-take
-- pickDropItem arg (rack replacement flag only). true on a clean write.
local function rr_set(obj, name, v)
    return (pcall(function() obj:set_field(name, v) end))
end

-- Verified replacement method call (one primitive arg) under pcall: (true, result) or (false, nil).
local function rr_call(md, obj, arg)
    if md == nil then return false, nil end
    local ok, v = pcall(function() return md:call(obj, arg) end)
    if ok then return true, v end
    return false, nil
end

-- Ownership (racks, drops, replacement candidates, rack_display). Returns true | false | nil (unknown).
-- Owned: primary weapon block false, the guard's sticky owned / AP-received set, or isUnlockWeapon true. Unowned:
-- isUnlockWeapon false. The unit bit 0x80 never decides. owned_provider (configure_rack_suppress opts) keeps its
-- override semantics; for a drop (strict) its false also needs isUnlockWeapon read false.
DR.own = function(sdk_, wid, strict)
    if RG.prim_owned(wid) then return true end
    local g = package.loaded["pragmata_ap.weapon_state_guard"]
    if type(g) == "table" and type(g.owned) == "function" then
        local gok, gv = pcall(g.owned, wid)
        if gok and gv == true then return true end
    end
    local uok, un = false, nil
    if DR.unlock_md ~= nil then
        local sok, wm = pcall(sdk_.get_managed_singleton, DR.WM)
        if sok and wm ~= nil then uok, un = rr_call(DR.unlock_md, wm, wid) end
    end
    if uok and un == true then return true end
    local unowned = uok and un == false
    if _rs_owned_provider ~= nil then
        local pok, o = pcall(_rs_owned_provider, wid)
        if not pok then return nil end
        if o == true then return true end
        if o == false and (unowned or not strict) then return false end
        return nil
    end
    if unowned then return false end
    return nil
end

-- Candidate ownership: DR.own per id. Returns id -> true|false for positively read ids only (unknown ids are absent).
local function rr_owned(sdk_, ids)
    local out = {}
    for _, c in ipairs(ids) do
        local ok, v = pcall(DR.own, sdk_, c, false)
        if ok and type(v) == "boolean" then out[c] = v end
    end
    return out
end

-- generateNewWeapon(O)._WeaponInfo._RemainingBulletNum (the arg a vanilla O take would carry; constant per
-- weapon, so cached). nil = unknown.
local function rr_default_bullets(o)
    local c = _rr_bullets[o]
    if c ~= nil then return c end
    local ok, acq = rr_call(_rr_md.new_weapon, nil, o)
    if not ok or acq == nil then return nil end
    local nwi = field(acq, "_WeaponInfo")
    if nwi == nil or u32(field(nwi, "_ID")) ~= o then return nil end
    local b = i32(field(nwi, "_RemainingBulletNum"))
    -- generateNewWeapon can return 0 early in a boot (prewarm); a cached 0 would yield "nothing" for every
    -- replacement. b <= 0 = unknown: never cached, so prewarm retries and a later take re-queries.
    if b == nil or b <= 0 then return nil end
    _rr_bullets[o] = b
    return b
end

-- Per-weapon default bullet counts = the dispenser request arg's bullets. The fallback when generateNewWeapon yields no
-- positive value. Only weapons with a known default; others -> bullets_unknown. "Request count = generateNewWeapon
-- default" is confirmed directly only for Charge Piercer (take-time bullets_out 4) and Stasis Net (3); the other values
-- are taken from the request counts.
RRC.BULLET_DEFAULTS = { [860467045] = 4,  -- Charge Piercer (request 4; take-time bullets_out 4)
                        [163051433] = 4,  -- Shockwave (request 4)
                        [2427932221] = 3,   -- Stasis Net (request 3; take-time bullets_out 3)
                        [2600790876] = 8,  -- Sticky Bombs (request 8)
                        [3613536690] = 60,  -- Photon Laser (request 60)
                        [2620883957] = 4,  -- Riot Blaster (request 4)
                        [3320209826] = 12 }  -- Homing Missiles (request 12)
-- The bullets every replacement writes (take-time, native dispenser, rack display): positive or nil, never 0.
-- Order: cache, then generateNewWeapon (skipped with no_call: the dispenser request runs on a game worker thread and
-- must make no allocating game call), then the BULLET_DEFAULTS table.
function RRC.bullets(o, no_call)
    local b = _rr_bullets[o]
    if b == nil and not no_call then b = rr_default_bullets(o) end
    if b == nil then b = RRC.BULLET_DEFAULTS[o] end
    return b
end

-- Native consume piece (see the note at GWP_TYPE): align the take arg's inline _ItemQuantityInfo._ID
-- (value type: copy, write, store back, read back) from W to O, so the pickDropItem lambda never looks W up in the
-- player's weapon list. Returns "ok" | "same" (already O) | "mismatch" (neither W nor O: untouched) | "failed"
-- (restored to W = the vanilla take) | "off" (piece unverified).
function RRC.qty_align(info, w, o)
    if RRC.qty ~= "armed" or info == nil then return "off" end
    local q = field(info, "_ItemQuantityInfo")
    local id = u32(field(q, "_ID"))
    if id == o then return "same" end
    if id ~= w then return "mismatch" end
    if rr_set(q, "_ID", o) and rr_set(info, "_ItemQuantityInfo", q)
            and u32(field(field(info, "_ItemQuantityInfo"), "_ID")) == o then
        return "ok"
    end
    local r = field(info, "_ItemQuantityInfo")              -- best-effort restore of W (the arg is per take)
    if r ~= nil and u32(field(r, "_ID")) ~= w and rr_set(r, "_ID", w) then rr_set(info, "_ItemQuantityInfo", r) end
    return "failed"
end

-- Hide fallback piece: the driver's own onUpdate (and onStart after a load) hides a rack whose
-- _BooleanSwitcStatusHandle._IsOn reads true. true = _IsOn reads true afterwards.
function RRC.hide_rack(this)
    local bs = field(this, "_BooleanSwitcStatusHandle")
    if bs == nil or runtime_type(bs) ~= RRC.BSD then return false end
    if bool(field(bs, "_IsOn")) == true then return true end
    if not rr_set(bs, "_IsOn", true) or bool(field(bs, "_IsOn")) ~= true then return false end
    if RRC.hide_dirty then rr_set(bs, "_IsDirty", true) end
    return true
end

-- Display flag only: O = the player's unlocked weapon of W's category (rack_display.choose: slotted first, else any
-- unlocked, fixed order). A slotted O at full (or unreadable) ammo is not eligible: the vanilla rack of an equipped,
-- full weapon refuses the take, and pickDropItem cannot refuse (it would spawn a glitch drop) -> suppression. An owned
-- but unslotted O gets the vanilla owned-weapon path (swap wheel). Returns (O, nil) or (nil, reason).
local function rd_pick(sdk_, inv, wid, rr)
    if _rd == nil then return nil, "display_unavailable" end
    local ids = _rd.category_ids(wid)
    if #ids == 0 then return nil, "no_category" end
    local owned = rr_owned(sdk_, ids)
    local slot = {}
    local o, how = _rd.choose(wid, owned, function(c)
        local ok, has = rr_call(_rr_md.has_gadget, inv, c)
        slot[c] = ok and has == true
        return slot[c]
    end)
    if o == nil then return nil, how end
    rr.pick = how
    if slot[o] then
        local mok, mx = rr_call(_rr_md.is_max_bullet, inv, o)
        if not (mok and mx == false) then
            rr.full_ammo = tostring(o) .. (mok and "" or "?")
            return nil, "all_candidates_full_ammo"
        end
    end
    return o, nil
end

-- Replacement attempt for unowned, non-excluded rack weapon W. Returns (O, rr) after a verified rewrite
-- of the arg's WeaponItemInfo, else (nil, rr) with rr.replace_reason (caller suppresses).
rr_try = function(sdk_, inv, info, wi, wid)
    local rr = {}
    local function fail(why) rr.replace_reason = why; return nil, rr end
    if _rr_state ~= "armed" then return fail("replace_unverified") end
    if inv == nil or wi == nil or runtime_type(wi) ~= "app.WeaponItemInfo"
        then return fail("weapon_info_unreadable") end
    rr.bullets_in = i32(field(wi, "_RemainingBulletNum"))
    local id_in = u32(field(wi, "_ID"))
    if id_in ~= wid or rr.bullets_in == nil then return fail("weapon_info_unreadable") end
    rr.acq_item_id = u32(field(field(info, "_ItemQuantityInfo"), "_ID"))   -- evidence only (never written)
    local o
    if _rd_enabled then
        local why
        o, why = rd_pick(sdk_, inv, wid, rr)
        if o == nil then return fail(why) end
    else
        local ids = {}
        for _, c in ipairs(_rr_candidates) do
            if c ~= wid and not RR_NEVER[c] then ids[#ids + 1] = c end
        end
        local owned = rr_owned(sdk_, ids)
        local eligible, full, any_owned = {}, {}, false
        for _, c in ipairs(ids) do
            if owned[c] == true then
                local ok, has = rr_call(_rr_md.has_gadget, inv, c)
                if ok and has == true then
                    any_owned = true
                    local mok, mx = rr_call(_rr_md.is_max_bullet, inv, c)
                    if mok and mx == false then eligible[#eligible + 1] = c       -- full / unreadable = not eligible
                    else full[#full + 1] = tostring(c) .. (mok and "" or "?") end
                end
            end
        end
        if #full > 0 then rr.full_ammo = table.concat(full, ",") end
        if #eligible == 0 then return fail(any_owned and "all_candidates_full_ammo" or "no_owned_candidate") end
        o = eligible[(wid % #eligible) + 1]                  -- deterministic for a given W + owned set
    end
    local b = RRC.bullets(o)
    if b == nil then return fail("bullets_unknown") end
    local w1 = rr_set(wi, "_RemainingBulletNum", b)
    local w2 = w1 and rr_set(wi, "_ID", o)
    if not w2 or u32(field(wi, "_ID")) ~= o or i32(field(wi, "_RemainingBulletNum")) ~= b then
        rr_set(wi, "_ID", wid)                              -- best-effort restore of W's original values;
        rr_set(wi, "_RemainingBulletNum", rr.bullets_in)    -- the original is skipped anyway (suppression)
        return fail("rewrite_unverified")
    end
    rr.replaced_with, rr.bullets_out = o, b
    -- after the verified wi rewrite only; failure = the vanilla take
    rr.native = RRC.qty_align(info, wid, o)
    return o, rr
end

-- Display flag only: the take arg already carries the O this instance shows (the game built the item from the
-- rewritten holder). Vanilla O take, except a slotted O at full (or unreadable) ammo -> skip (pickDropItem of a
-- full owned weapon spawns a glitching world drop and leaves the rack); the skip decision names W (runner placeholder).
local function rd_native_take(inv, info, wid, rack, now)
    local ok, has = rr_call(_rr_md.has_gadget, inv, wid)
    if ok and has == true then
        local mok, mx = rr_call(_rr_md.is_max_bullet, inv, wid)
        if not (mok and mx == false) then
            rack.skipped = true
            rs_record(rack.weapon_id, rack, true, "as_owned_full_ammo", now,
                      { full_ammo = tostring(wid) .. (mok and "" or "?") })
            return "skip"
        end
    end
    rack.native = true
    rs_record(wid, rack, false, "as_owned_native", now, { native = RRC.qty_align(info, rack.weapon_id, wid) })
    return nil
end

-- ---------------------------------------------------------------------------
-- Drop rule (DR.on; see DR at the top). Every body below runs inside the caller's pcall.
-- ---------------------------------------------------------------------------
-- Own bounded decision log (block key rack_suppress.drop_rule.decisions).
DR.record = function(wid, skipped, reason, now, rr)
    local e = { weapon_id = wid, skipped = skipped, reason = reason, game_timestamp = math.floor(now * 1000),
                __order = DR.ORDER }
    if rr ~= nil then
        e.replaced_with, e.replace_reason, e.full_ammo, e.native =
            rr.replaced_with, rr.replace_reason, rr.full_ammo, rr.native
        e.bullets_in, e.bullets_out = rr.bullets_in, rr.bullets_out
    end
    if DR.n < DR.CAP then
        DR.n = DR.n + 1
        DR.log[DR.n] = e
    else
        for i = 2, DR.n do DR.log[i - 1] = DR.log[i] end
        DR.log[DR.n] = e
        DR.dropped = DR.dropped + 1
    end
    return e
end

-- Rack suppression flag on (from try_install, before DR.install): verify WeaponManager.isUnlockWeapon(System.UInt32)
-- -> System.Boolean (an AP unlock-only delivery never sets 0x80). The ownership source of DR.own for racks AND drops.
-- Unverified -> DR.unlock_md stays nil (DR.own then knows only the primary block / guard set: unknown = vanilla).
DR.verify_unlock = function(sdk_)
    if type(sdk_.get_managed_singleton) ~= "function" then return end
    local md = resolve_method(sdk_, DR.WM, "isUnlockWeapon(System.UInt32)", "isUnlockWeapon")
    if md == nil or not method_ok(md, { { exact = "System.UInt32" } }, DR.WM) then return end
    local rok, rtn = pcall(function() return full_name(md:get_return_type()) end)
    if rok and rtn == "System.Boolean" then DR.unlock_md, DR.sdk = md, sdk_ end
end

-- via.GameObject.destroy(via.GameObject) -> System.Void (static-ness read from the metadata) and the verified
-- Component.get_GameObject getter: both or the consume piece stays off ("unverified"; the drop stays).
DR.verify_consume = function(sdk_)
    if DR.CONSUME_MODE ~= "armed" then DR.cons = "off"; return end
    DR.cons = "unverified"
    if _md.comp_go == nil then return end
    local md = resolve_method(sdk_, DR.GO, "destroy(via.GameObject)", "destroy")
    if md == nil then return end
    local sok, st = pcall(function() return md:is_static() end)
    if not sok or type(st) ~= "boolean" then return end
    local rok, rtn = pcall(function() return full_name(md:get_return_type()) end)
    if rok and rtn == "System.Void" and method_ok(md, { { exact = DR.GO } }, DR.GO, st) then
        DR.destroy_md, DR.destroy_static, DR.cons = md, st, "armed"
    end
end

-- Install (flag on only, from try_install after the pin + TARGETS): needs the verified isUnlockWeapon read
-- (DR.verify_unlock) and hooks the pinned acquireItems method `pmd` a second time (acquisition_observer owns the first
-- hook; stamp_gate + overdrive_block already share ReinforceManager.purchase).
-- Anything unverified -> the rule stays off (vanilla drops).
DR.install = function(sdk_, pmd)
    local function no(why) DR.state, DR.blocker = "unverified", why end
    if not _rs_enabled then return no("needs_rack_suppress") end
    if _hooks.pick_drop_item ~= "armed" then return no("pick_drop_item_unarmed") end
    if type(sdk_.get_managed_singleton) ~= "function" then return no("sdk_unavailable") end
    if DR.unlock_md == nil then return no("is_unlock_weapon_unverified") end
    if not pcall(sdk_.hook, pmd, DR.pre, DR.post) then return no("hook_failed") end
    DR.state, DR.blocker = "armed", nil
    if not pcall(DR.verify_consume, sdk_) then DR.cons = "unverified" end
end

-- acquireItems PRE / POST (flag on + armed only). PRE: a DropWeaponContainerObject take is in flight (one-shot); any
-- other container clears the mark. POST: a suppressed take's drop is consumed (DR.consume), then the mark is cleared.
-- Always CALL_ORIGINAL / retval unchanged.
DR.pre = function(args)
    if DR.state == "armed" and _enabled and not _faulted then
        local ok = pcall(function()
            DR.cur = nil
            local this = DR.sdk.to_managed_object(args[2])
            if runtime_type(this) == DR.TYPE then DR.cur = { used = false, this = this } end
        end)
        if not ok then DR.cur = nil end
    end
    return _call_original
end

DR.post = function(retval)
    local d = DR.cur
    DR.cur = nil
    if d ~= nil and d.consume == true and DR.cons == "armed" and _enabled and not _faulted then
        if not pcall(DR.consume, d) and d.entry ~= nil then d.entry.consume = "consume_error" end
    end
    return retval
end

-- rs_decide, no rack take in flight. -> nil (vanilla) | "replace" | "skip". A weapon pickDropItem outside a drop take
-- keeps "no_rack_take" (main decision log).
DR.decide = function(sdk_, wid, now, inv, info, wi)
    local d = DR.cur
    if d == nil or d.used then rs_record(wid, _rs_inflight, false, "no_rack_take", now); return nil end
    d.used = true
    local function no(reason) DR.record(wid, false, reason, now); return nil end
    if DR.sim ~= false then return no(DR.sim == true and "training_sim" or "sim_unknown") end
    if RG.on and RG.mod ~= nil then  -- a keyed (catalog) container: reward_gate owns it
        local ok, open = pcall(RG.mod.container_window_open)
        if ok and open == true then return no("keyed_container") end
    end
    if _rs_excl_weapons[wid] or RS_ALWAYS_EXCLUDED[wid] then return no("story_excluded") end
    local pok, owned = pcall(DR.own, sdk_, wid, true)  -- never the 0x80 bit alone
    if not pok or type(owned) ~= "boolean" then return no("ownership_unknown") end
    if owned then return no("already_owned") end
    if _rr_enabled then
        local rok, o, rr = pcall(rr_try, sdk_, inv, info, wi, wid)
        if not rok then o, rr = nil, { replace_reason = "replace_error" } end
        if o ~= nil then DR.record(wid, false, "replaced", now, rr); return "replace" end
        d.entry, d.consume = DR.record(wid, true, "suppressed", now, rr), true
        return "skip"
    end
    d.entry, d.consume = DR.record(wid, true, "suppressed", now), true
    return "skip"
end

-- acquireItems POST of a suppressed drop take (CONSUME_MODE armed + destroy verified): destroy the drop's GameObject
-- (= the vanilla pickup's end state: no drop, no prompt). The outcome is the decision's `consume` field.
DR.consume = function(d)
    local go = call0("comp_go", d.this)
    local ok = false
    if go ~= nil and runtime_type(go) == DR.GO then
        ok = rr_call(DR.destroy_md, (not DR.destroy_static) and go or nil, go)
    end
    if d.entry ~= nil then d.entry.consume = ok and "destroyed" or "consume_failed" end
end

DR.block = function()
    local dec = {}
    for i = 1, DR.n do dec[i] = DR.log[i] end
    local b = { enabled = DR.on, state = DR.state, blocker = DR.blocker, sim_vanilla = DR.simv, sim = DR.sim,
                consume = DR.cons, decisions = dec, dropped = DR.dropped, __order = DR.BLOCK_ORDER }
    if ND.on then b.native, b.__order = ND.block(), ND.DR_ORDER end  -- native-drop flag only: block unchanged while off
    return b
end

-- Returns "skip" only when every skip condition holds (see header); "replace" only with the replacement
-- flag after a verified rewrite; logs every decision.
local function rs_decide(sdk_, ev, now, inv, info, wi)
    local wid = ev.weapon_id
    if wid == nil or wid == 0 then return nil end          -- not a weapon drop: untouched, not logged
    local rack = _rs_inflight
    local function no(reason) rs_record(wid, rack, false, reason, now); return nil end
    if ev.ap_grant_flag then return no("own_grant") end
    if rack == nil or (now - rack.t) > RS_INFLIGHT_MAX_AGE or rack.t > now then
        if DR.state == "armed" then return DR.decide(sdk_, wid, now, inv, info, wi) end
        return no("no_rack_take")
    end
    if DR.simv and DR.sim == true then return no("training_sim") end  -- sim racks stay vanilla (sim flag on)
    if _rd_enabled and rack.shown ~= nil and wid == rack.shown and wid ~= rack.weapon_id then
        return rd_native_take(inv, info, wid, rack, now)
    end
    if rack.weapon_id ~= wid then return no("rack_weapon_mismatch") end
    if _rs_excl_weapons[wid] or RS_ALWAYS_EXCLUDED[wid] or (rack.spawn_id ~= nil and _rs_excl_spawns[rack.spawn_id])
        then
        return no("story_excluded")
    end
    local pok, owned = pcall(DR.own, sdk_, wid, false)  -- never the 0x80 bit alone
    if not pok or type(owned) ~= "boolean" then return no("ownership_unknown") end
    if owned then return no("already_owned") end
    if _rr_enabled then
        local rok, o, rr = pcall(rr_try, sdk_, inv, info, wi, wid)
        if not rok then o, rr = nil, { replace_reason = "replace_error" } end
        if o ~= nil then
            rack.replaced = o
            rs_record(wid, rack, false, "replaced", now, rr)
            return "replace"                                -- the original runs with the rewritten arg
        end
        rack.skipped = true
        rs_record(wid, rack, true, "suppressed", now, rr)
        return "skip"
    end
    rack.skipped = true
    rs_record(wid, rack, true, "suppressed", now)
    return "skip"
end

-- Display flag only (rack take PRE): remember the instance key + the O it shows for rs_decide, and give rack_display
-- its take-time inspect fallback (a rack_inspect committed before this take's rack_get event).
local function rd_take_pre(sdk_, args, ev)
    local ok, key = pcall(sdk_.to_int64, args[2])
    if not ok or type(key) ~= "number" then return end
    _rs_inflight.key = key
    local sok, shown = pcall(_rd.shown_for, key)
    if sok then _rs_inflight.shown = shown end
    pcall(_rd.on_take, key, ev.weapon_id, ev.position, ev.is_get_before)
end

local function rack_pre(sdk_, t, args, this, ev)
    local cfg = field(this, "_Configure")
    ev.weapon_id = u32(field(cfg, "_WeaponID"))
    if ev.weapon_id == 0 then return false end              -- not a weapon rack config
    ev.config_trigger_hash = u32(field(cfg, "_TriggerNameHash"))
    ev.is_get_before = read_is_get(this)
    local trig = object_arg(sdk_, t, args, 1)
    local owner = nil
    if trig ~= nil then
        ev.arg_type = runtime_type(trig)
        ev.trigger_hash = u32(field(trig, "_TriggerNameHash"))
        owner = field(trig, "_Owner")
    end
    local go, source = call0("driver_go", this), "driver_gameobject"
    if go == nil and owner ~= nil then go, source = owner, "trigger_owner" end
    if go ~= nil then
        local pos, tr = read_position(go)
        if pos ~= nil then ev.position, ev.position_source = pos, source end
        ev.spawn_id = read_spawn_id(go, tr)
    end
    if _rs_enabled then
        _rs_inflight = { weapon_id = ev.weapon_id, spawn_id = ev.spawn_id, t = clock(), skipped = false, this = this }
        if _rd_enabled and _rd ~= nil then rd_take_pre(sdk_, args, ev) end
    end
    return true
end

finish_rack = function(entry)
    local ev = entry.ev
    local ok, after = pcall(read_is_get, entry.this)
    if ok then ev.is_get_after = after end
    commit(ev)
    local rack = _rs_inflight
    _rs_inflight = nil
    -- Assumed flip not observed after a skipped take: log only (a _IsGet write is save-affecting).
    if rack ~= nil and (rack.skipped or rack.replaced ~= nil or rack.native) and after ~= true then
        rs_record(rack.weapon_id, rack, false, "rack_isget_unflipped", clock())
        -- consume guards: _IsGet READ false (unreadable never writes), this take's pickDropItem returned (its POST
        -- ran), and the in-flight rack is this invocation's driver
        if (rack.replaced ~= nil or rack.native) and not rack.skipped and _rr_consume
                and (after ~= false or rack.gave ~= true or rack.this ~= entry.this) then
            rs_record(rack.weapon_id, rack, false, "consume_skipped", clock())
        elseif (rack.replaced ~= nil or rack.native) and not rack.skipped and _rr_consume then
            local status = field(entry.this, "_StatusHandle")
            local ok = status ~= nil and runtime_type(status) == GWP_TYPE and rr_set(status, "_IsGet", true)
                and read_is_get(entry.this) == true
            if ok and _rr_dirty then rr_set(status, "_IsDirty", true) end
            rs_record(rack.weapon_id, rack, false, ok and "consumed_by_mod" or "consume_failed", clock())
            -- _IsGet alone never hides the rack; the driver's onUpdate hides on _BooleanSwitcStatusHandle._IsOn
            -- (tried even if the _IsGet write failed: _IsOn is what hides; hide_rack has its own read-back)
            if RRC.hide == "armed" then
                local hok, hidden = pcall(RRC.hide_rack, entry.this)
                rs_record(rack.weapon_id, rack, false, (hok and hidden) and "hidden_by_mod" or "hide_failed", clock())
                if hok and hidden and rack.key ~= nil and _rd ~= nil then pcall(_rd.note_taken, rack.key) end
            end
        end
    end
    -- taken = hidden (_IsOn): a respawned rack keeps _IsGet true but stays live; _IsOn unreadable -> _IsGet
    if rack ~= nil and rack.key ~= nil and _rd ~= nil then
        local bs, on = field(entry.this, "_BooleanSwitcStatusHandle"), nil
        if bs ~= nil then on = bool(field(bs, "_IsOn")) end
        if on == true or (on == nil and after == true) then pcall(_rd.note_taken, rack.key) end
    end
end

record_pre = function(sdk_, t, args)
    if args == nil then drop(); return end
    local this = sdk_.to_managed_object(args[2])
    local tn = runtime_type(this)
    if tn == nil or tn ~= t.type_name then drop(); return end   -- exact runtime type only
    local now = clock()
    if not rate_ok(t.kind, now) then drop(); return end
    local ev = new_event(t, now, tn)
    if t.kind == "rack_get" then
        if not rack_pre(sdk_, t, args, this, ev) then return end
        local st = storage()
        if st ~= nil then
            st.wp_entry = { this = this, ev = ev }
        else
            -- Single-slot fallback: a previous entry whose POST never ran is committed
            -- with is_get_after unknown (the bridge quarantines it, never sends it).
            if _slot ~= nil then commit(_slot.ev) end
            _slot = { this = this, ev = ev }
        end
        return
    end
    if _rd_enabled and _rd ~= nil then pcall(_rd.invalidate_ownership) end   -- inventory may change: re-read later
    local info = object_arg(sdk_, t, args, 1)
    if info ~= nil then
        ev.arg_type = runtime_type(info)
        if t.kind == "pick_drop_item" then
            local wi = field(info, "_WeaponInfo")
            if wi ~= nil then ev.weapon_id = u32(field(wi, "_ID")) end
            if _rs_enabled then
                local verdict = rs_decide(sdk_, ev, now, this, info, wi)
                local r = _rs_inflight
                if r ~= nil and not r.skipped and (verdict == "replace" or (verdict == nil and r.native)) then
                    local st = storage()
                    if st ~= nil then st.wp_pick_rack = r end       -- POST sets r.gave
                end
                commit(ev)
                return verdict
            end
        else
            ev.weapon_id = u32(field(info, "_ID"))
        end
    end
    commit(ev)
end

-- ---------------------------------------------------------------------------
-- Native dispenser drop (ND.on; see ND at the top). Hook bodies run under pcall; PREs always CALL_ORIGINAL.
-- ---------------------------------------------------------------------------
ND.record = function(d, now)
    d.game_timestamp, d.__order = math.floor(now * 1000), ND.ORDER
    if ND.n < ND.CAP then
        ND.n = ND.n + 1
        ND.log[ND.n] = d
    else
        for i = 2, ND.n do ND.log[i - 1] = ND.log[i] end
        ND.log[ND.n] = d
        ND.dropped = ND.dropped + 1
    end
end

ND.block = function()
    local dec, c = {}, { __order = ND.COUNT_ORDER }
    for i = 1, ND.n do dec[i] = ND.log[i] end
    for _, k in ipairs(ND.COUNT_ORDER) do c[k] = ND.c[k] end
    return { enabled = true, state = ND.state, blocker = ND.blocker, sm75 = ND.sm75, counts = c,
             decisions = dec, dropped = ND.dropped, __order = ND.BLOCK_ORDER }
end

-- Main thread (note_snapshot, per poll): cache generateNewWeapon(O) bullets for every candidate. The dispenser request
-- on a worker thread makes no allocating generateNewWeapon call (RRC.bullets(o, true): cache, else the BULLET_DEFAULTS
-- table, else unknown; the request path still reads ownership / position). generateNewWeapon
-- can return 0 early in a boot: 0 is not cached, so after the first WARM_MAX polls the retry continues at a low
-- rate (every WARM_MAX-th poll) until every candidate is cached.
ND.prewarm = function()
    ND.warm_n = ND.warm_n + 1
    if ND.warm_n > ND.WARM_MAX and ND.warm_n % ND.WARM_MAX ~= 0 then return end
    local all = true
    for _, c in ipairs(_rr_candidates) do
        if rr_default_bullets(c) == nil then all = false end
    end
    if all then ND.warm = true end
end

-- The calling thread's key: the thread context every hook gets as args[1] (one per game thread). nil = unreadable.
ND.key = function(args)
    local ok, k = pcall(ND.sdk.to_int64, args[1])
    if ok and type(k) == "number" and k == k and k ~= 0 then return k end
    return nil
end

ND.prune = function(now)
    for k, e in pairs(ND.scope) do
        if now - e.t > ND.SCOPE_MAX or e.t > now then ND.scope[k] = nil; ND.ns = ND.ns - 1 end
    end
end

-- requestItemDrop PRE: open this thread's dispenser scope (the driver + time); POST closes it unless already consumed.
ND.disp_pre = function(args)
    if ND.state == "armed" and _enabled and not _faulted then
        local ok = pcall(function()
            ND.c.dispenser_calls = ND.c.dispenser_calls + 1
            local st, key = storage(), ND.key(args)
            local this = key and ND.sdk.to_managed_object(args[2])
            if st == nil or key == nil or runtime_type(this) ~= ND.DISP
                then ND.c.no_scope = ND.c.no_scope + 1; return end
            local now = clock()
            if ND.scope[key] == nil then
                if ND.ns >= ND.SCOPE_CAP then ND.prune(now) end
                if ND.ns >= ND.SCOPE_CAP then ND.c.no_scope = ND.c.no_scope + 1; return end
                ND.ns = ND.ns + 1
            end
            local e = { this = this, ptr = args[2], t = now,  -- w: its _DropItems id (= W)
                        w = u32(field(field(this, "_DropItems"), "_ID")) }
            ND.scope[key] = e
            st.nd_key, st.nd_e = key, e
        end)
        if not ok then ND.c.errors = ND.c.errors + 1 end
    end
    return _call_original
end

ND.disp_post = function(retval)
    if ND.state == "armed" then
        local ok = pcall(function()
            local st = storage()
            if st == nil or st.nd_key == nil then return end
            if ND.scope[st.nd_key] == st.nd_e then ND.scope[st.nd_key] = nil; ND.ns = ND.ns - 1 end
            st.nd_key, st.nd_e = nil, nil
        end)
        if not ok then ND.c.errors = ND.c.errors + 1 end
    end
    return retval
end

-- sm75 onUpdate PRE / POST (every frame, see the cost note at ND): open / close this thread's reused scope entry.
ND.d75_open = function(args)                                  -- named (no per-frame closure)
    ND.c.calls75 = ND.c.calls75 + 1
    local st, key = storage(), ND.key(args)
    if st == nil or key == nil then return end
    local e = ND.s75[key]
    if e == nil then
        if ND.s75n >= ND.SCOPE_CAP then ND.sm75 = "scope_cap"; return end  -- visible in the block; stops PRE and POST
        e = { drv = "sm75", hit = false }
        ND.s75[key], ND.s75n = e, ND.s75n + 1
    end
    e.ptr, e.t, e.open, e.this, e.hit = args[2], clock(), true, nil, false
    st.nd75 = e
end

ND.d75_close = function()
    local st = storage()
    local e = st and st.nd75
    if e ~= nil then e.open, e.this, st.nd75 = false, nil, nil end
end

ND.d75_pre = function(args)
    if ND.sm75 == "armed" and ND.state == "armed" and _enabled and not _faulted then
        if not pcall(ND.d75_open, args) then ND.c.errors = ND.c.errors + 1 end
    end
    return _call_original
end

ND.d75_post = function(retval)
    if ND.sm75 == "armed" then
        if not pcall(ND.d75_close) then ND.c.errors = ND.c.errors + 1 end
    end
    return retval
end

-- requestDropItemAndGetItemBackup PRE: the first request of a live sm90 dispenser scope on this thread is decided
-- (one-shot). A live sm75 scope (onUpdate on this thread) stays open until a weapon request was decided: the node slot
-- request (no weapon id) comes through untouched and does not consume it.
ND.req_pre = function(args)
    if ND.state == "armed" and _enabled and not _faulted then
        local ok = pcall(function()
            local key = ND.key(args)
            local e = key and ND.scope[key]
            local is75 = false
            if e == nil then
                local e2 = key and ND.s75[key]
                if e2 == nil or not e2.open then return end
                e, is75 = e2, true
            else
                ND.scope[key] = nil; ND.ns = ND.ns - 1             -- one-shot
            end
            local now = clock()
            if now - e.t > ND.SCOPE_MAX or e.t > now then ND.c.stale = ND.c.stale + 1; return end
            if is75 then
                if e.this == nil then e.this = ND.sdk.to_managed_object(e.ptr) end
                if runtime_type(e.this) ~= ND.DISP75 then ND.c.no_scope = ND.c.no_scope + 1; return end
            else
                ND.c.scoped = ND.c.scoped + 1
            end
            ND.decide(ND.sdk.to_managed_object(args[5]), args[5], e, now)
            if is75 and e.hit then e.open, ND.c.scoped75 = false, ND.c.scoped75 + 1 end   -- scoped75 = weapon requests
        end)
        if not ok then ND.c.errors = ND.c.errors + 1 end
    end
    return _call_original
end

-- Stable per-dispenser seed (the rack rule's rack_display.seed_for): PropCore ContextID, else position, else address.
ND.seed = function(e)
    local go, ctx, pos = call0("driver_go", e.this), nil, nil
    if go ~= nil and ND.core_t ~= nil and _md.go_comp ~= nil then
        local ok, core = pcall(function() return _md.go_comp:call(go, ND.core_t) end)
        if ok and runtime_type(core) == ND.CORE_TYPE then
            local s = reflect.guid_string(field(field(core, "_ContextID"), "_RawID"))
            if type(s) == "string" then
                s = string.lower(s)
                if s ~= ZERO_GUID and string.find(s, GUID_PATTERN) then ctx = s end
            end
        end
    end
    if ctx == nil and go ~= nil then
        local p = read_position(go)
        if p ~= nil then pos = { x = p[1], y = p[2], z = p[3] } end
    end
    local kok, key = pcall(ND.sdk.to_int64, e.ptr)
    return _rd.seed_for(ctx, pos, kok and key or nil), ctx and "ctx" or (pos and "pos" or "key")
end

-- Addresses of request args this module rewrote (bounded), evidence only (counts.reused_seen): a rewritten object that
-- comes back reads O (owned -> already_owned); the same address with W again is a reset or a reused slot (never
-- blocks).
ND.addr = function(ptr)
    local ok, a = pcall(ND.sdk.to_int64, ptr)
    if ok and type(a) == "number" and a ~= 0 then return a end
    return nil
end

ND.reused = function(a)
    if a == nil then return false end
    for i = 1, #ND.seen do if ND.seen[i] == a then return true end end
    return false
end

-- W -> O on the request's own AcquisitionItemInfo: rr_try's WeaponItemInfo writes, then the inline _ItemQuantityInfo
-- id (RRC.qty_align), each read back. Any failure restores W's values (qty_align restores its own). -> "ok" | reason.
ND.rewrite = function(acq, wi, w, o, b, bin)
    local ok = rr_set(wi, "_RemainingBulletNum", b) and rr_set(wi, "_ID", o)
        and u32(field(wi, "_ID")) == o and i32(field(wi, "_RemainingBulletNum")) == b
        and u32(field(field(acq, "_WeaponInfo"), "_ID")) == o
    local q = ok and RRC.qty_align(acq, w, o) or nil
    if q == "ok" then return "ok" end
    rr_set(wi, "_ID", w)
    rr_set(wi, "_RemainingBulletNum", bin)
    if u32(field(wi, "_ID")) ~= w or i32(field(wi, "_RemainingBulletNum")) ~= bin
            or u32(field(field(acq, "_ItemQuantityInfo"), "_ID")) ~= w then
        return "restore_failed"
    end
    return q ~= nil and ("qty_" .. q) or "rewrite_unverified"
end

-- sm75 own-weapon check (the sm90 e.w analog; field reads only, inside an actual weapon request): W must be the
-- dispenser's _RemoveItemInfo._ID (the slot just requested) or one of the _ID values in its _DropItemList (_items[0 ..
-- _size-1];
-- the union covers both orders of the game's list update: the list goes 2 -> 1 and _RemoveItemInfo = the requested
-- slot). Unreadable = false (the W drop and the take-time rule run). No keyed_container guard: that window belongs to
-- container drops, not to a dispenser's own onUpdate request.
ND.in_list = function(this, w)
    local ok, r = pcall(function()
        if u32(field(field(this, "_RemoveItemInfo"), "_ID")) == w then return true end
        local l = field(this, "_DropItemList")
        local n, items = i32(field(l, "_size")), field(l, "_items")
        if n == nil or n > 16 or items == nil then return false end
        for i = 0, n - 1 do
            if u32(field(items:get_element(i), "_ID")) == w then return true end
        end
        return false
    end)
    return ok and r == true
end

-- One dispenser request: the rack rule for its weapon W (DR.decide's guards, rack_display's chooser). Logs every
-- weapon decision; non-weapon requests are untouched and unlogged.
ND.decide = function(acq, ptr, e, now)
    if runtime_type(acq) ~= RRC.ACQ then return end
    local wi = field(acq, "_WeaponInfo")
    local w = u32(field(wi, "_ID"))
    if w == nil or w == 0 or runtime_type(wi) ~= RR_WI_TYPE then return end
    e.hit = true                                               -- a weapon request: consumes an sm75 scope
    if e.drv == nil and (e.w == nil or e.w ~= w) then          -- sm90: not the scoped dispenser's own weapon: untouched
        ND.record({ weapon_id = w, reason = "not_this_dispenser", driver = "sm90" }, now)
        ND.c.vanilla = ND.c.vanilla + 1
        return
    end
    if e.drv ~= nil and not ND.in_list(e.this, w) then         -- sm75: only a weapon of THIS dispenser's own list
        ND.record({ weapon_id = w, reason = "not_this_dispenser", driver = e.drv }, now)
        ND.c.vanilla = ND.c.vanilla + 1
        return
    end
    local d = { weapon_id = w, bullets_in = i32(field(wi, "_RemainingBulletNum")), driver = e.drv or "sm90" }
    local function no(reason)
        d.reason = reason
        ND.record(d, now)
        ND.c.vanilla = ND.c.vanilla + 1
    end
    if u32(field(field(acq, "_ItemQuantityInfo"), "_ID")) ~= w or d.bullets_in == nil
        then return no("acq_unreadable") end
    if DR.sim ~= false then return no(DR.sim == true and "training_sim" or "sim_unknown") end
    if _rs_excl_weapons[w] or RS_ALWAYS_EXCLUDED[w] then return no("story_excluded") end
    local pok, owned = pcall(DR.own, ND.sdk, w, true)  -- never the 0x80 bit alone
    if not pok or type(owned) ~= "boolean" then return no("ownership_unknown") end
    if owned then return no("already_owned") end
    local seed
    seed, d.seed = ND.seed(e)
    local o, how = _rd.choose(w, rr_owned(ND.sdk, _rd.category_ids(w)), nil, seed)
    if o == nil then return no(how or "no_candidate") end
    d.replaced_with, d.pick = o, how
    d.bullets_out = RRC.bullets(o, true)
    if d.bullets_out == nil then return no("bullets_unknown") end
    local a = ND.addr(ptr)
    if ND.reused(a) then ND.c.reused_seen = ND.c.reused_seen + 1 end
    local r = ND.rewrite(acq, wi, w, o, d.bullets_out, d.bullets_in)
    if r ~= "ok" then return no(r) end
    if a ~= nil then
        ND.seen_i = ND.seen_i % ND.SEEN_CAP + 1
        ND.seen[ND.seen_i] = a
    end
    d.reason = "rewritten"
    ND.record(d, now)
    ND.c.rewritten = ND.c.rewritten + 1
end

ND.ret_is = function(md, want)
    local ok, rn = pcall(function() return full_name(md:get_return_type()) end)
    return ok and rn == want
end

ND.pinned = function(sdk_, md, fn)
    local ok, a = pcall(function() return sdk_.to_int64(md:get_function()) end)
    return ok and a == fn
end

-- Install (flag on, from try_install after DR.install): needs the drop rule armed (its take-time rule is the fallback
-- for every W drop), the rack display flags (category chooser), the verified replacement writes + inline-id piece, hook
-- storage, AcquisitionItemInfo._WeaponInfo, and both targets with their exact signatures, return types and code
-- pointers. Anything else -> unverified, no hook (the take-time rule applies).
ND.install = function(sdk_)
    local function no(why) ND.state, ND.blocker = "unverified", why end
    ND.sdk = sdk_
    if DR.state ~= "armed" then return no("needs_drop_rule") end
    if not M.rack_display_enabled() or _rd == nil then return no("needs_rack_display") end
    if _rr_state ~= "armed" or RRC.qty ~= "armed" then return no("replace_unverified") end
    if _thread == nil then return no("hook_storage_unavailable") end
    local fok, fgood = pcall(function()
        local f = sdk_.find_type_definition(RRC.ACQ):get_field("_WeaponInfo")
        return f ~= nil and full_name(f:get_type()) == RR_WI_TYPE and f:is_static() == false
    end)
    if not (fok and fgood == true) then return no("acq_layout") end
    local dmd = resolve_method(sdk_, ND.DISP, ND.DISP_SIG, "requestItemDrop")
    if dmd == nil or not method_ok(dmd, {}, ND.DISP) or not ND.ret_is(dmd, "System.Void")
            or not ND.pinned(sdk_, dmd, ND.DISP_FN) then
        return no("dispenser_unverified")
    end
    local rmd = resolve_method(sdk_, ND.IM, ND.REQ_SIG, ND.REQ_NAME)
    local rok, skipped = false, nil
    if rmd ~= nil then rok, skipped = method_ok(rmd, ND.REQ_PARAMS, ND.IM) end
    if not rok or skipped[3] or not ND.ret_is(rmd, ND.REQ_RET) or not ND.pinned(sdk_, rmd, ND.REQ_FN) then
        return no("request_unverified")
    end
    if type(sdk_.typeof) == "function" then                     -- optional: the seed's ContextID read
        local tok, ct = pcall(sdk_.typeof, ND.CORE_TYPE)
        if tok and ct ~= nil then ND.core_t = ct end
    end
    if not pcall(sdk_.hook, rmd, ND.req_pre, post_identity) then return no("hook_failed") end
    if not pcall(sdk_.hook, dmd, ND.disp_pre, ND.disp_post) then return no("dispenser_hook_failed") end
    -- Sector 4 (optional: any failure leaves sm90 armed and the sm75 dispensers on the take-time rule).
    local d75 = resolve_method(sdk_, ND.DISP75, ND.DISP75_SIG, "onUpdate")
    if d75 == nil or not method_ok(d75, {}, ND.DISP75) or not ND.ret_is(d75, "System.Void")
            or not ND.pinned(sdk_, d75, ND.DISP75_FN) then
        ND.sm75 = "unverified"
    elseif pcall(sdk_.hook, d75, ND.d75_pre, ND.d75_post) then
        ND.sm75 = "armed"
    else
        ND.sm75 = "hook_failed"
    end
    ND.state, ND.blocker = "armed", nil
end

-- Display flag only: hands rack_display the verified getters / ownership / slot / ammo reads of this module and the
-- event sink (its rack_inspect events share this ring and wseq). rack_display verifies and hooks its own target.
local function rd_inv_call(sdk_, md, id)
    local ok, inv = pcall(sdk_.get_managed_singleton, INVENTORY_TYPE)
    if not ok or inv == nil then return nil end
    local cok, v = rr_call(md, inv, id)
    if cok and type(v) == "boolean" then return v end
    return nil
end

install_display = function(sdk_)
    if _rd == nil then return end
    local deps = {
        sdk = sdk_, thread = _thread, call_original = _call_original, clock = clock,
        ready = (_rr_state == "armed"),
        go_of = function(this) return call0("driver_go", this) end,
        go_tr = function(go) return call0("go_tr", go) end,
        comp_go = function(c) return call0("comp_go", c) end,
        component = function(go, st)
            if _md.go_comp == nil or go == nil or st == nil then return nil end
            local ok, c = pcall(function() return _md.go_comp:call(go, st) end)
            if ok then return c end
            return nil
        end,
        position = function(go) return (read_position(go)) end,
        owned = function(ids) return rr_owned(sdk_, ids) end,
        slotted = function(id) return rd_inv_call(sdk_, _rr_md.has_gadget, id) end,
        is_max = function(id) return rd_inv_call(sdk_, _rr_md.is_max_bullet, id) end,
        emit = function(ev) commit(ev) end,
        bullets = function(o) return RRC.bullets(o) end,
        excluded = function(w) return (_rs_excl_weapons[w] or RS_ALWAYS_EXCLUDED[w]) == true end,
        in_sim = function() return DR.simv and DR.sim == true end,  -- no as-owned display inside a sim
    }
    pcall(_rd.install, sdk_, deps, _rd_opts)
end

local function rd_block()
    if _rd ~= nil then
        local ok, b = pcall(_rd.block)
        if ok and type(b) == "table" then return b end
    end
    return { enabled = true, state = "unavailable", __order = { "enabled", "state" } }
end

-- ---------------------------------------------------------------------------
-- Poll-side API (observer.build_snapshot, <= 2 Hz)
-- ---------------------------------------------------------------------------
-- ctx = { scene_hashes = <scene.current_hashes|nil>, game_mode = <game_mode section|nil> }.
function M.sample_context(ctx)
    local ok, err = pcall(function()
        local scene = {}
        local src = ctx and ctx.scene_hashes
        if type(src) == "table" and not src.incomplete and not src.truncated
                and #src <= SCENE_HASH_CAP then
            local seen = {}
            for i = 1, #src do
                local h = src[i]
                if type(h) ~= "number" or h ~= math.floor(h) or h < 0 or h > UINT32_MAX then
                    scene = {}
                    break
                end
                if not seen[h] then
                    seen[h] = true
                    scene[#scene + 1] = h
                end
            end
        end
        local gm = ctx and ctx.game_mode
        local phase, playable = nil, nil
        if type(gm) == "table" then
            local p = gm.current_phase
            if type(p) == "number" and p == math.floor(p) and p >= INT32_MIN and p <= INT32_MAX then
                phase = p
            end
            if type(gm.is_playable) == "boolean" then playable = gm.is_playable end
        end
        _ctx_scene, _ctx_phase, _ctx_playable = scene, phase, playable
    end)
    if not ok then fault("context_error", err) end
end

local function hooks_obj()
    local h = { __order = HOOK_ORDER }
    for _, t in ipairs(TARGETS) do
        local s = _hooks[t.kind]
        if s == nil then
            if not _enabled then s = "off"
            elseif _attempted then s = "not_installed"   -- install stopped before this target
            else s = "pending" end
        end
        h[t.kind] = s
    end
    return h
end

local function disabled_block(boot_id)
    return {
        schema = SCHEMA, enabled = false, known = false, state = "off", blocker = nil,
        truncated = false, boot_id = boot_id, next_wseq = 0, dropped = 0, hooks = hooks_obj(),
        position_ready = false, spawn_id_ready = false, spawn_read_errors = 0, last_error = nil,
        events = {}, __order = BLOCK_ORDER,
    }
end

function M.block(boot_id)
    if type(boot_id) ~= "string" then
        if _own_boot_id == nil then
            _own_boot_id = string.format("wpk-%d", math.floor(clock() * 1000))
        end
        boot_id = _own_boot_id
    end
    if not _enabled then return disabled_block(boot_id) end
    local ok, b = pcall(function()
        local events = {}
        for i = 1, _count do events[i] = _ring[i] end
        local b = {
            schema = SCHEMA, enabled = true,
            known = (_state == "armed" or _state == "partial") and not _faulted,
            state = _state, blocker = _blocker, truncated = _truncated, boot_id = boot_id,
            next_wseq = _next_wseq, dropped = _dropped, hooks = hooks_obj(),
            position_ready = (_md.driver_go ~= nil and _md.go_tr ~= nil and _md.tr_pos ~= nil),
            spawn_id_ready = (_systype ~= nil), spawn_read_errors = _spawn_read_errors,
            last_error = _last_error, events = events, __order = BLOCK_ORDER,
        }
        if _rs_enabled then
            local dec = {}
            for i = 1, _rs_log_n do dec[i] = _rs_log[i] end
            b.rack_suppress = { enabled = true, decisions = dec, dropped = _rs_dropped, __order = RS_BLOCK_ORDER }
            if _rr_enabled then
                local cands = {}
                for i, w in ipairs(_rr_candidates) do cands[i] = w end
                b.rack_suppress.replace = { enabled = true, state = _rr_state, blocker = _rr_blocker,
                                            candidates = cands, consume = _rr_consume, native = RRC.qty,
                                            hide = RRC.hide, take_fn = RRC.take_fn, __order = RR_STATE_ORDER }
                b.rack_suppress.__order = RS_BLOCK_ORDER_RR
                if _rd_enabled then
                    b.rack_suppress.display = rd_block()
                    b.rack_suppress.__order = RS_BLOCK_ORDER_RD
                end
            end
            -- drop rule / sim vanilla / native-drop flags only: block unchanged while all are off
            if DR.on or DR.simv or ND.on then
                b.rack_suppress.drop_rule = DR.block()
                local ro = {}
                for i, k in ipairs(b.rack_suppress.__order) do ro[i] = k end
                ro[#ro + 1] = "drop_rule"
                b.rack_suppress.__order = ro
            end
            local o = {}
            for i, k in ipairs(b.__order) do o[i] = k end
            o[#o + 1] = "rack_suppress"
            b.__order = o
        end
        return b
    end)
    if ok then return b end
    fault("block_error", b)
    local d = disabled_block(boot_id)
    d.enabled, d.state, d.blocker, d.last_error = true, _state, _blocker, _last_error
    return d
end

function M.status()
    local kinds = {}
    for _, t in ipairs(TARGETS) do
        if _hooks[t.kind] == "armed" then kinds[#kinds + 1] = t.kind end
    end
    return {
        enabled = _enabled, state = _state, blocker = _blocker, armed_kinds = kinds,
        faulted = _faulted, retained = _count, next_wseq = _next_wseq,
        truncated = _truncated, dropped = _dropped, last_error = _last_error,
        hook_storage = (_thread ~= nil),
    }
end

M._internals = {
    SCHEMA = SCHEMA, RING_CAP = RING_CAP, RATE_MAX = RATE_MAX, RATE_WINDOW = RATE_WINDOW,
    TARGETS = TARGETS, AP_GRANT_FLAG_KEY = AP_GRANT_FLAG_KEY,
    PINNED_BUILD_CODE_POINTER = PINNED_BUILD_CODE_POINTER,
}

return M
