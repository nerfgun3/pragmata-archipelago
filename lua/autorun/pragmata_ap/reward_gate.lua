-- pragmata_ap.reward_gate: optional gate that withholds vanilla rewards. Off unless an entry flag turns a kind on.
-- Kinds: containers (pickups, containers, box drops, hacking nodes), props (GetItemSettings props, Storage Expander),
-- sims (simulation mission rewards) and rem_gift (the Cabin Coin of an Earth Memory hand-in).
-- Called by the entry poll and by the acquisition and weapon pickup observers' hooks. Reads the runner's
-- pragmata_ap/suppress_keys.json (schema pragmata.suppress_keys/1) from the poll, never inside a hook; a missing,
-- invalid or stale key file suppresses nothing. Writes the observer.json block reward_suppress (schema
-- pragmata.reward_suppress/1).
-- Safety: only the inner grant is skipped, inside a short window that the caller's PRE opens and its POST closes. Story
-- items are refused before any skip, key items only when the key file lists them, and our own deliveries are never
-- gated. Gate state is plain data; managed objects are read only inside the hook that received them.

local reflect = require("pragmata_ap.reflect")

local M = {}

local SCHEMA        = "pragmata.reward_suppress/1"
local KEYS_PATH     = "pragmata_ap/suppress_keys.json"
local KEYS_SCHEMA   = "pragmata.suppress_keys/1"
local KEYS_PERIOD   = 1.0  -- s between key-file reads (same as rack_display MARKER_PERIOD)
local KEYS_MAX_READ = 1048576    -- bytes; a larger file is invalid (nothing suppressed)
local KEYS_CAP      = 4096       -- entries read per kind
local BOX_MARK_CAP = 256  -- remembered keyed-box drop marks (a capacity bound, never a time limit: the oldest
                                 -- mark is evicted only when 256 newer ones exist; a slot keys ~111 boxes)
local HANDIN_WINDOW_MAX = 1.0  -- s; onGiftCutScenePlayEnd PRE -> first Cabin Coin acquire (about 2 ms apart)
local WINDOW_MAX    = 0.5        -- s; an older window has expired and never skips
local POS_TOL       = 0.05  -- m (same frame as acquisition_observer's position)
local DEDUP_SEC     = 0.25       -- s; a repeat skip of one key inside this is counted `dedup`, no new event
local DEDUP_MAX     = 256
local RING_CAP      = 64
local NOKEY_RATE    = 4          -- no_key events per NOKEY_WINDOW (counters always count)
local NOKEY_WINDOW  = 1.0
local NOKEY_QUIET_TYPE = "app.DropFilamentContainerObject"   -- enemy filament drops: counted, never an event
local NODE_DROP_TYPE   = "app.DropActiveSkillContainerObject" -- hacking-node pickups (no_key events add perk_id + pos)
local SIM_ITEMS_CAP = 8
local CAND_LIVE     = 5.0  -- s; a candidate PRE older than this is not in flight (its POST was lost)
local CABIN_COIN    = 701076331
local UINT32_MAX, TWO32, TWO31 = 4294967295, 4294967296, 2147483648
local MAX_AP        = 9007199254740991
local MAX_ERROR_LEN = 120
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"   -- session runner re-entrancy marker
local GATE_KEY = "__PRAGMATA_AP_REWARD_GATE_V1__"                  -- { clear_windows } for the session runner
local GUID_PATTERN = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local ZERO_GUID    = "00000000-0000-0000-0000-000000000000"

-- Verified-source constants. nil = not verified -> that kind's skip path stays 'unverified'.
-- Sim mission id source at applyReward time: CurrentData (MissionManager +0x18 = get_CurrentData; both
-- onMissionSucceeded and applyReward read the cleared mission's goals from it; its ID.Hash keys the mission's state /
-- database units = the catalog's training_sim source.mission_id, mission_state Unit.Hash).
local SIM_MISSION_ID_FIELD = "CurrentData"
-- Set REM_HANDIN_CALLER to one REM_CANDIDATES method full name once a live capture shows it in
-- flight at the hand-in's acquireInventoryItemMain(701076331). Nil = window mode.
local REM_HANDIN_CALLER = nil
-- Hacking-node replacement sub-mode (containers kind). Only the candidate logging is left: the spawn-time
-- NODE_DISPLAY_MODE below does the actual replacement.
--   "off"      an unowned keyed node pickup is skipped (the runner sends the check + Luna placeholder).
--   "log_only" the same behaviour; the skip event also names the owned node it WOULD use (replace_candidate).
local NODE_REPLACE_MODE = "log_only"
local NODE_REPLACE_MODES = { off = true, log_only = true }
local XP_MODES = { off = true, log_only = true, armed = true }  -- storage expander modes
-- Hacking-node display rewrite at spawn. "off": no spawn hook (pickup-time rules only, no node markers).
-- "log_only": hook app.DropActiveSkillContainerObject.startDropItemEffect PRE and log the decision per keyed node
-- spawn (display_candidate X -> Y / display_no_owned / display_adopt_candidate); never write. "armed": a keyed,
-- unowned node X with an owned node Y (vanilla_perk_ids, never X, never a story perk): the spawned container shows
-- and grants Y, and the gate remembers entry -> X for the pickup. No owned node, unknown owned set or any failure
-- writes nothing (the pickup skip + placeholder rule applies).
local NODE_DISPLAY_MODE = "armed"
local NODE_DISPLAY_MODES = { off = true, log_only = true, armed = true }
local NODE_MARKERS = true  -- AP marker above live keyed node pickups (needs the spawn hook, log_only or armed)
local NODE_MARKER_PATH   = "pragmata_ap/node_markers.json"  -- runner (tools/live_session.py write_node_markers)
local NODE_MARKER_SCHEMA = "pragmata.node_markers/1"
local NODE_MARKER_MAX_READ, NODE_MARKER_MAX_IDS = 4096, 64
local NODE_MARKER_RANGE  = 25.0  -- m from the camera (same as rack_display MARKER_RANGE)
local NODE_MARKER_LIFT   = 1.45  -- m above the container root (rack: float-icon offset 1.0 + MARKER_LIFT 0.45)
local NODE_ICON_HALF     = 13  -- ap_notify_overlay.draw_icon default 26 px box (same as rack_display ICON_HALF)
local NODE_CAM_MAX_AGE   = 2.0  -- s: an older camera sample draws nothing (same as rack_display CAM_MAX_AGE)
local NODE_INST_CAP      = 64        -- marker instances
-- s: a marker view older than this -> no node markers (same as rack_display VIEW_MAX_AGE)
local NODE_VIEW_MAX_AGE  = 3.0
local NODE_REWRITE_CAP   = 128       -- remembered entry -> X rewrites
local NODE_EVENT_GAP     = 5.0       -- s between repeated spawn events of one entry

-- Code pointers of the supported game build.
local PIN_TRIGGER_PROCESS   = 0x1457C7910  -- option Param triggerProcess
local PIN_ACQUIRE_ITEM_MAIN = 0x140830B10   -- InventoryManager.acquireItemMain
local PIN_NODE_DROP_EFFECT  = 0x14098C6B0  -- DropActiveSkillContainerObject.startDropItemEffect

-- Never suppressed (refused before any skip), whatever the key file says: the Gen Chip 594303752 and its GUI
-- key-item block (1363364141 / 725482672 / 3530230425), the Shelter License Key hashes (bridge/native_session_grant.py
-- STORY_CRITICAL_REFUSED and the related story key items) and the story Earth Memory "Globe" 1449550544 (its
-- scripted pickup stays vanilla: the Sector 1 door needs it).
local STORY_ITEM_IDS = { 594303752, 1363364141, 725482672, 3530230425,
                         1802091743, 3549133694, 1764290202, 37185847, 3018310814, 1449550544 }
-- Story abilities, checked as item id and perk id: Lim Eraser 3553535700, Cleanse 4251594225, Deletion Protocol
-- 3372994762, Overdrive 1908363473 (bridge/native_session_grant.py STORY_ABILITY_PERKS), story Scan 2481915581.
local STORY_PERK_IDS = { 3553535700, 4251594225, 3372994762, 1908363473, 2481915581 }
-- Key items: suppressed only when the key file's shuffled_item_ids lists them. Red Gate Key hashes 2429803748 /
-- 410847773 / 1786547206 / 772735750 (related items in the catalog build's story key items), the 15 other Earth
-- Memories (bridge/grant_mapping.py REM_INVENTORY_IDS) and the 6 Training Data (TRAINING_DATA_IDS).
local KEY_ITEM_IDS = { 2429803748, 410847773, 1786547206, 772735750,
                       2817286685, 2716541145, 1591402201, 3929263919, 3084090558, 60698712, 1123299822,
                       1966150077, 1951767408, 546576816, 3440652198, 3970737334, 1650242729, 3136906403, 1010019990,
                       1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365 }
-- Hacking nodes: family item 2943986455 (PerkItemInfo._ItemID; acquirePerk takes the node path only for it) and the 8
-- node perk ids (worlds/pragmata/catalog.json hacking_node native.perk_selector_id): Decode, Multihack, Confuse,
-- Heat, Freeze, Expose, Drain, Chain. Keyed container perks are nodes too (the runner keys only node items).
local NODE_FAMILY = 2943986455
local NODE_PERK_IDS = { 1585667794, 3889127890, 4085891812, 1317660761, 911942583, 155565408, 4063943238, 3074270727 }
-- Per-entry prop arming: the only item ids a props entry may arm while the props kind is log_only. Red Gate Key
-- 2429803748 (GetItemSettings item of the 4 world key cases sm72_055_10), Cartridge Holder 3940343410 (the 2 holder
-- props sm32_015_30; acquireItemMain x1 inside the window) and Training Data (the 6 sm72_053_10 Switch Props; each
-- prop's item id is its catalog row stage_item_key.item_id). Not the Storage Expander 1931569026: its prop grants
-- from sm72_045_10PropDriver.onDemoTriggerEvent -> acquireItemMain, outside any GetItemSettings window.
local PROP_ARMABLE_IDS = { 2429803748, 3940343410,
                           1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365 }
local STORY, STORY_PERK, KEY_ITEM, NODE_PERK, PROP_ARMABLE = {}, {}, {}, {}, {}
for _, v in ipairs(STORY_ITEM_IDS) do STORY[v] = true end
for _, v in ipairs(STORY_PERK_IDS) do STORY_PERK[v] = true end
for _, v in ipairs(KEY_ITEM_IDS) do KEY_ITEM[v] = true end
for _, v in ipairs(NODE_PERK_IDS) do NODE_PERK[v] = true end
for _, v in ipairs(PROP_ARMABLE_IDS) do PROP_ARMABLE[v] = true end

-- Hook specs. params: Lua patterns (false = any type); objects: param indexes that must be reference types.
local SPECS = {
    trigger = { types = { "app.GetItemSettings.Param", "app.GetItemSettings/Param" }, name = "triggerProcess",
                sig = "triggerProcess(app.InteractTrigger)", params = { "^app%.InteractTrigger$" },
                declaring = "^app%.GetItemSettings[%./]Param$", pin = PIN_TRIGGER_PROCESS,
                method = "app.GetItemSettings.Param.triggerProcess" },
    item_main = { types = { "app.InventoryManager" }, name = "acquireItemMain",
                  sig = "acquireItemMain(app.AcquisitionItemInfo, app.InventoryManager.AcquireItemOptions)",
                  params = { "^app%.AcquisitionItemInfo$", "^app%.InventoryManager[%./]AcquireItemOptions$" },
                  declaring = "^app%.InventoryManager$", pin = PIN_ACQUIRE_ITEM_MAIN, objects = { 1 },
                  method = "app.InventoryManager.acquireItemMain" },
    set_ctx = { types = { "app.MapDataManager" }, name = "setGetItemContextId",
        sig = "setGetItemContextId(app.ContextID)",
                params = { "^app%.ContextID$" }, declaring = "^app%.MapDataManager$",
                method = "app.MapDataManager.setGetItemContextId" },
    -- TDB type 33703 slot 45; applyRewardExternal (slot 44) is a jump to it
    apply_reward = { types = { "app.MissionManager" }, name = "applyReward", sig = "applyReward()", params = {},
                     declaring = "^app%.MissionManager$", pin = 0x1447C1890,
                         method = "app.MissionManager.applyReward" },
    inv_main = { types = { "app.InventoryManager" }, name = "acquireInventoryItemMain",
                 sig = "acquireInventoryItemMain(System.UInt32, System.Int32, app.InventoryManager.AcquireItemOptions)",
                 params = { "^System%.UInt32$", "^System%.Int32$", "^app%.InventoryManager[%./]AcquireItemOptions$" },
                 declaring = "^app%.InventoryManager$", method = "app.InventoryManager.acquireInventoryItemMain" },
    node_effect = { types = { "app.DropActiveSkillContainerObject" }, name = "startDropItemEffect",
                    sig = "startDropItemEffect()", params = {}, declaring = "^app%.DropActiveSkillContainerObject$",
                    pin = PIN_NODE_DROP_EFFECT, method = "app.DropActiveSkillContainerObject.startDropItemEffect" },
    -- Storage Expander prop driver (TDB type 28110 slot 5; item = the
    -- .cctor's static GetItemID). Pin and item id live here: the main chunk is at Lua's 200-local limit.
    expander = { types = { "app.sm72_045_10PropDriver" }, name = "onDemoTriggerEvent",
                 sig = "onDemoTriggerEvent(System.UInt32)", params = { "^System%.UInt32$" },
                 declaring = "^app%.sm72_045_10PropDriver$", pin = 0x144765910, item_id = 1931569026,
                 method = "app.sm72_045_10PropDriver.onDemoTriggerEvent" },
}
-- Position chain read inside the spawn hook / the camera sample (same as acquisition_observer's read path).
local POS_SPECS = { { "via.Component", "get_GameObject()", "get_GameObject" },
                    { "via.GameObject", "get_Transform()", "get_Transform" },
                    { "via.Transform", "get_Position()", "get_Position" } }
local PARAM_PATTERN = "^app%.GetItemSettings[%./]Param$"
-- REM hand-in caller candidates (<= 6 SDK-verified names; the REM gift data is Ch05000SafeRoomTalkUserData, so the
-- Ch05000 talk driver's gift methods lead).
-- gift = the driver whose GiftItem / _NowSelectedGiftInfo._GiftItemID name the REM being handed in.
local REM_CANDIDATES = {
    { types = { "app.Ch05000SafeRoomTalkDriver" }, name = "onMenuChangeAction",
      sig = "onMenuChangeAction(System.UInt32, app.Ch05000GiftInfo, System.UInt32)",
      params = { "^System%.UInt32$", "^app%.Ch05000GiftInfo$", "^System%.UInt32$" },
      declaring = "^app%.Ch05000SafeRoomTalkDriver$", gift = true },
    { types = { "app.Ch05000SafeRoomTalkDriver" }, name = "updateGiftMenuSelectedWait",
      sig = "updateGiftMenuSelectedWait()", params = {}, declaring = "^app%.Ch05000SafeRoomTalkDriver$", gift = true },
    { types = { "app.Ch05000SafeRoomTalkDriver" }, name = "onGiftCutScenePlayEnd", params = { false },
      declaring = "^app%.Ch05000SafeRoomTalkDriver$", gift = true },
    { types = { "app.Ch05000SafeRoomTalkDriver" }, name = "openGiftResultUI",
      sig = "openGiftResultUI(System.UInt32, System.Int32)", params = { "^System%.UInt32$", "^System%.Int32$" },
      declaring = "^app%.Ch05000SafeRoomTalkDriver$", gift = true },
    { types = { "app.gui.ui5130" }, name = "executeGift", sig = "executeGift(System.Int32)",
      params = { "^System%.Int32$" }, declaring = "^app%.gui%.ui5130$" },
    { types = { "app.Ch06000SafeRoomTalkDriver" }, name = "onDemoTriggerEvent",
        sig = "onDemoTriggerEvent(System.UInt32)",
      params = { "^System%.UInt32$" }, declaring = "^app%.Ch06000SafeRoomTalkDriver$" },
}
for _, c in ipairs(REM_CANDIDATES) do c.method = c.types[1] .. "." .. c.name end

local KINDS = { "containers", "props", "sims", "rem_gift" }
local CALLERS = { "container", "prop", "rem", "expander" }
local COUNTERS = { "skipped", "vanilla_no_key", "story_refused", "weapon_to_rack", "window_expired",
                   "stale_window_cleared", "dedup", "node_replaced", "box_marked", "box_unlinked" }
local LOADED = { "containers", "boxes", "props", "props_armed", "sims", "rem_gifts", "shuffled" }
-- node events add perk_id / replace_candidate / replace_error / replaced_with_perk only when set (appended keys)
local EVENT_ORDER = { "seq", "t", "kind", "key", "ap", "match", "item_id", "qty", "skipped", "log_only", "reason",
                      "type", "method", "in_flight" }
local BLOCK_ORDER = { "schema", "state", "blocker", "keys_loaded", "keys_error", "counters", "events", "node_replace",
                      "node_display", "expander", "box_link" }
local ND_ORDER = { "mode", "state", "blocker", "holder", "markers", "marker_file", "pending", "drawn", "frame_errors",
                   "view", "hidden", "scene_hidden",
                   "spawns", "keyed", "candidates", "rewritten", "adopted", "failed", "replaced", "instances",
                       "rewrites" }

-- ---------------------------------------------------------------------------
-- State (plain data only)
-- ---------------------------------------------------------------------------
local K = {}                 -- kind -> { on, log_only, state = off|log_only|armed|unverified, blocker }
for _, k in ipairs(KINDS) do K[k] = { on = false, log_only = false, state = "off", blocker = nil } end
local W = {}                 -- caller -> window { kind, key, ap, match, depth, t, used, log_only } | nil
local HW = nil                -- REM hand-in window { t, used } opened by onGiftCutScenePlayEnd PRE (window mode only)
local PB = {}  -- keyed-box drop marks: drop ContextID guid -> { key, ap, s } (consumed by pick_pre)
local D, DT = {}, {}         -- caller -> depth, os.clock of the last PRE
for _, c in ipairs(CALLERS) do D[c], DT[c] = 0, 0 end
local C = {}
for _, n in ipairs(COUNTERS) do C[n] = 0 end
local _ring, _count, _seq = {}, 0, 0
local _dedup, _dedup_n = {}, 0
local _nokey_ts, _nokey_i = {}, 1
local _keys, _keys_text, _keys_t, _keys_error = nil, nil, nil, "not_loaded"
local _keys_parsed, _keys_parse_err, _keys_written = nil, nil, nil   -- last parse of the file text + its written_at
local KEYS_MAX_AGE = 300         -- s: a key file whose written_at is missing/older is treated as neutral (runner gone)
local _sim_done = {}         -- mission id -> true (boot-local: suppressed once, repeats stay vanilla)
local CAND = {}              -- REM candidate index -> { depth, t, rem_id, seen, armed }
for i = 1, #REM_CANDIDATES do CAND[i] = { depth = 0, t = 0, rem_id = nil, seen = false, armed = false } end
local S = { attempted = false, sdk = nil, call_original = nil, skip_original = nil, last_error = nil,
            sim_field = SIM_MISSION_ID_FIELD, rem_caller = REM_HANDIN_CALLER, set_ctx_obj = false,
            item_main_obj = false, env = {}, node_replace = NODE_REPLACE_MODE, node_display = NODE_DISPLAY_MODE,
            node_markers = NODE_MARKERS }
S.item_main_hooked = false   -- true once triggerProcess + acquireItemMain are hooked
S.pw_id = 1028629837  -- primary weapon block: Pulse Carbine (a field: the main chunk is at Lua's local limit)
-- Box-drop attribution (see M.box_pre). types = app.DropItemContainerObject and its 5 subclasses; is_drop = the
-- same as a set; gc = via.GameObject.getComponent(System.Type), sys[i] / core_sys = sdk.typeof of types[i] /
-- app.ItemCore (install).
-- n = live marks in PB. state: off | armed | unverified (read path not resolved -> no mark, boxes stay vanilla).
S.bx = { state = "off", blocker = nil, gc = nil, sys = {}, core_sys = nil, n = 0, is_drop = {},
         types = { "app.DropItemContainerObject", "app.DropPassiveSkillContainerObject",
                   "app.DropFilamentContainerObject", "app.DropActiveSkillContainerObject",
                   "app.DropWeaponContainerObject", "app.PropFilamentContainerObject" } }
for _, n in ipairs(S.bx.types) do S.bx.is_drop[n] = true end
-- sims: mission id -> { ap } | AMBIG for every sim a valid suppress key file listed this boot (same slot|seed scope;
-- a scope change resets it). Eligible until suppressed once (_sim_done), also after the runner dropped the sim.
S.sim_sticky, S.sim_scope = {}, nil
-- Hacking-node display rewrite + markers (plain data only; method definitions resolved at install are metadata).
local ND = { state = "off", blocker = nil, holder = "off", markers = "off", mk_state = "none", pending = {},
             pending_n = 0, cam = nil, cam_t = nil, drawn = 0, frame_errors = 0, pos_md = nil, set_acq = nil,
             get_acq = nil, holder_acq = false, icon = nil,
             view_fn = nil, view = nil, view_t = nil, hidden = nil, scene_hidden = 0,  -- marker view
             n = { spawns = 0, keyed = 0, candidates = 0, rewritten = 0, adopted = 0, failed = 0, replaced = 0 } }
local RW, RW_n = {}, 0       -- entry id (pos key) -> { x, y, t, adopted }: a keyed node container showing owned node y
-- entry id -> { pos, x, t, taken, v3 }: marker instances (keyed node containers seen spawning)
local NI, NI_n = {}, 0
local ND_EV, ND_EV_n = {}, 0 -- entry id -> os.clock of its last spawn event (throttle)
local node_poll = nil        -- node display section: marker file read / camera sample (from M.poll)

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
    if v >= 0 and v <= UINT32_MAX then return v end
    if v >= -TWO31 and v < 0 then return v + TWO32 end   -- sign-extended uint read
    return nil
end

local function i32(v)
    v = int(v)
    if v == nil then return nil end
    if v >= -TWO31 and v < TWO31 then return v end
    if v >= TWO31 and v <= UINT32_MAX then return v - TWO32 end
    return nil
end

local function finite(v)
    return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

local full_name = util.full_name

local function runtime_type(obj)
    if obj == nil then return nil end
    local ok, td = pcall(function() return obj:get_type_definition() end)
    if not ok then return nil end
    local n = full_name(td)
    if n == nil or n == "" then return nil end
    return string.sub(n, 1, 128)
end

local field = reflect.field

-- An auto-property field under its plain or compiler backing name (the SDK shows both as get_X).
local function pfield(obj, name)
    local v = field(obj, name)
    if v == nil then v = field(obj, "<" .. name .. ">k__BackingField") end
    return v
end

local function guid_norm(s)
    if type(s) ~= "string" then return nil end
    s = string.lower(s)
    if s == ZERO_GUID or not string.find(s, GUID_PATTERN) then return nil end
    return s
end

-- app.ContextID -> its _RawID (System.Guid) as a canonical lowercase string; nil when empty/unreadable.
local function ctx_guid(ctx)
    if ctx == nil then return nil end
    local raw = field(ctx, "_RawID")
    if raw == nil then return nil end
    local ok, s = pcall(reflect.guid_string, raw)
    if not ok then return nil end
    return guid_norm(s)
end

local function own_delivery()
    return rawget(_G, AP_GRANT_FLAG_KEY) ~= nil
end

local function fault(kind, err)
    local k = K[kind]
    if k ~= nil then k.state, k.blocker = "unverified", "hook_error" end
    local ok, msg = pcall(function()
        local s = tostring(kind) .. ": " .. tostring(err)
        return string.sub((string.gsub(s, "[%c\127]", " ")), 1, MAX_ERROR_LEN)
    end)
    S.last_error = ok and msg or tostring(kind)
end

-- ---------------------------------------------------------------------------
-- Events (bounded ring, monotonically increasing seq)
-- ---------------------------------------------------------------------------
local function emit(e)
    e.seq = _seq
    _seq = _seq + 1
    e.__order = EVENT_ORDER
    if _count < RING_CAP then
        _count = _count + 1
        _ring[_count] = e
    else
        for i = 2, _count do _ring[i - 1] = _ring[i] end
        _ring[_count] = e
    end
end

local function ev(kind, key, ap, match, item_id, qty, skipped, log_only, reason, now, perk_id)
    emit({ t = ms(now), kind = kind, key = key, ap = ap, match = match or "none", item_id = item_id, qty = qty,
           skipped = skipped == true, log_only = log_only == true, reason = reason, perk_id = perk_id })
end

-- Candidate evidence (never skips): runtime type / method full name / whether it was in flight.
local function ev_c(reason, key, ap, match, item_id, qty, tn, method, in_flight, now)
    emit({ t = ms(now), kind = "candidate", key = key, ap = ap, match = match or "none", item_id = item_id,
           qty = qty, skipped = false, log_only = true, reason = reason, type = tn, method = method,
           in_flight = in_flight == true })
end

local function nokey_rate_ok(now)
    local oldest = _nokey_ts[_nokey_i]
    if oldest ~= nil and now >= oldest and (now - oldest) < NOKEY_WINDOW then return false end
    _nokey_ts[_nokey_i] = now
    _nokey_i = (_nokey_i % NOKEY_RATE) + 1
    return true
end

local function dedup_hit(key, now)
    if key == nil then return false end
    local last = _dedup[key]
    if last == nil then
        if _dedup_n >= DEDUP_MAX then _dedup, _dedup_n = {}, 0 end
        _dedup_n = _dedup_n + 1
    end
    _dedup[key] = now
    return last ~= nil and now >= last and (now - last) <= DEDUP_SEC
end

-- Refusal reason for an item (and optional perk) id, or nil when it may be suppressed.
local function refuse(id, perk_id)
    if id ~= nil and (STORY[id] or STORY_PERK[id]) then return "story_critical" end
    if perk_id ~= nil and STORY_PERK[perk_id] then return "story_ability" end
    if id ~= nil and KEY_ITEM[id] and not (_keys ~= nil and _keys.shuffled[id]) then return "key_item_not_shuffled" end
    return nil
end

-- ---------------------------------------------------------------------------
-- Windows (caller PRE opens, caller POST closes; expiry + depth guard a POST lost to a throw)
-- ---------------------------------------------------------------------------
local function caller_enter(c, now)
    local d = D[c]
    if d > 0 and (now < DT[c] or now - DT[c] > WINDOW_MAX) then d = 0 end
    d = d + 1
    D[c], DT[c] = d, now
    return d
end

local function caller_exit(c)
    local d = D[c]
    if d <= 0 then return end
    local w = W[c]
    if w ~= nil and w.depth >= d then W[c] = nil end
    D[c] = d - 1
end

local function live_window(c, now)
    local w = W[c]
    if w == nil then return nil end
    if now < w.t or now - w.t > WINDOW_MAX then
        W[c] = nil
        C.window_expired = C.window_expired + 1
        ev(w.kind, w.key, w.ap, w.match, nil, nil, false, w.log_only, "window_expired", now)
        return nil
    end
    return w
end

local function clear_all(now)
    local n = 0
    for _, c in ipairs(CALLERS) do
        local w = W[c]
        if w ~= nil then
            n = n + 1
            W[c] = nil
            ev(w.kind, w.key, w.ap, w.match, nil, nil, false, w.log_only, "stale_window_cleared", now)
        end
        D[c] = 0
    end
    -- box-drop marks (PB) are not windows and stay: keyed by a drop's unique ContextID, which no own delivery produces
    if HW ~= nil then HW = nil; n = n + 1 end
    C.stale_window_cleared = C.stale_window_cleared + n
    return n
end

-- Called by the session runner's delivery executor before every native call (never inside a caller window).
function M.clear_windows(where)
    local ok, n = pcall(clear_all, clock())
    if ok then return n end
    return 0
end

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
local function any_on()
    for _, k in ipairs(KINDS) do if K[k].on then return true end end
    return false
end

-- opts = { containers, props, props_log_only, sims, rem_gift } (strict booleans).
-- sim_mission_id_field / rem_handin_caller / node_replace / node_display / node_markers override the module
-- constants (tests only).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    K.containers.on = opts.containers == true
    K.props.on, K.props.log_only = opts.props == true, opts.props_log_only == true
    K.sims.on = opts.sims == true
    K.rem_gift.on = opts.rem_gift == true
    K.containers.log_only = false
    if type(opts.sim_mission_id_field) == "string" then S.sim_field = opts.sim_mission_id_field end
    if type(opts.rem_handin_caller) == "string" then S.rem_caller = opts.rem_handin_caller end
    if NODE_REPLACE_MODES[opts.node_replace] then S.node_replace = opts.node_replace end
    if NODE_DISPLAY_MODES[opts.node_display] then S.node_display = opts.node_display end
    if type(opts.node_markers) == "boolean" then S.node_markers = opts.node_markers end
    if XP_MODES[opts.expander] then S.xp.mode = opts.expander end
    -- node markers draw from re.on_frame: registered here (the entry calls configure at script load; adding a frame
    -- callback from inside one is avoided), once, only when the spawn hook can arm. M.frame is a no-op until armed.
    if K.containers.on and S.node_display ~= "off" and S.node_markers and not S.frame_registered then
        local r = rawget(_G, "re")
        if type(r) == "table" and type(r.on_frame) == "function"
                and pcall(r.on_frame, function() M.frame() end) then
            S.frame_registered = true
        end
    end
    for _, k in ipairs(KINDS) do
        local r = K[k]
        if not r.on then r.state, r.blocker = "off", nil
        elseif not S.attempted then r.state, r.blocker = "unverified", "pending_install" end
    end
    if any_on() then
        pcall(rawset, _G, GATE_KEY, { clear_windows = M.clear_windows })
    end
    return any_on()
end

function M.enabled() return any_on() end

-- Flag on for this kind (host modules latch this at their install to decide whether to dispatch here).
function M.wants(kind)
    local k = K[kind]
    return k ~= nil and k.on == true
end

function M.install_attempted() return S.attempted end

-- ---------------------------------------------------------------------------
-- Key file (M.poll from the entry's frame-driven poll; never inside a hook)
-- ---------------------------------------------------------------------------
local AMBIG = { ambiguous = true }

local function ap_int(v)
    v = int(v)
    if v == nil or v <= 0 or v > MAX_AP then return nil end
    return v
end

local function vec3(v)
    if type(v) ~= "table" then return nil end
    local x, y, z = v[1], v[2], v[3]
    if not (finite(x) and finite(y) and finite(z)) or v[4] ~= nil then return nil end
    return { x, y, z }
end

local function put(map, key, rec)
    if map[key] == nil then map[key] = rec else map[key] = AMBIG end
end

-- Entry id of a keyed position (also the event key of a position match).
local function pos_key(p)
    return string.format("pos:%.3f,%.3f,%.3f", p[1], p[2], p[3])
end

-- Box vanilla item ids: item_ids list (preferred) or a scalar item_id (older key files) -> set { [id] = true } | nil.
local function box_ids(e)
    local set, any = {}, false
    if type(e.item_ids) == "table" then
        for i = 1, math.min(#e.item_ids, 16) do
            local id = u32(e.item_ids[i])
            if id ~= nil and id ~= 0 then set[id] = true; any = true end
        end
    end
    local one = u32(e.item_id)
    if one ~= nil and one ~= 0 then set[one] = true; any = true end
    return any and set or nil
end

-- doc (decoded JSON table) -> keys table, or nil + error string.
function M.parse_keys(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= KEYS_SCHEMA then return nil, "wrong_schema" end
    if doc.vanilla_rewards ~= "suppress" then return nil, "vanilla_rewards_not_suppress" end
    local out = { spawn = {}, pos_list = {}, box_pos = {}, box_key = {}, boxes = {}, props = {}, sims = {}, rem = {},
                  shuffled = {},
                  rem_all = doc.rem_all_in_slot == true, node_perks = {}, node_n = 0, prop_pos = {}, xp_n = 0,
                  n = { containers = 0, boxes = 0, props = 0, props_armed = 0, sims = 0, rem_gifts = 0, shuffled = 0 } }
    local lists = {}
    for _, name in ipairs({ "containers", "boxes", "props", "sims", "rem_gifts", "shuffled_item_ids" }) do
        local l = doc[name]
        if l == nil then l = {} end
        if type(l) ~= "table" then return nil, "bad_" .. name end
        lists[name] = l
    end
    local function each(name, fn)
        local l = lists[name]
        for i = 1, math.min(#l, KEYS_CAP) do
            if type(l[i]) == "table" or name == "shuffled_item_ids" then fn(l[i]) end
        end
    end
    each("containers", function(e)
        local ap, sid, p = ap_int(e.ap), guid_norm(e.spawn_id), vec3(e.pos)
        if ap == nil or (sid == nil and p == nil) then return end
        out.n.containers = out.n.containers + 1
        local ids = box_ids(e)                          -- vanilla item ids (optional; nil = no cross-check)
        local perk = u32(e.perk_id)                     -- hacking-node perk id (optional; 0/nil = none)
        if perk == 0 then perk = nil end
        if perk ~= nil then out.node_perks[perk] = true end
        local eid = p ~= nil and pos_key(p) or nil      -- entry id (node display rewrite / marker identity)
        local scn = u32(e.scene)  -- the pickup's catalog area scene id (optional; marker scope)
        if scn == 0 then scn = nil end
        if sid ~= nil then put(out.spawn, sid, { ap = ap, ids = ids, perk = perk, eid = eid }) end
        if p ~= nil then
            out.pos_list[#out.pos_list + 1] = { ap = ap, pos = p, spawn_id = sid, ids = ids, perk = perk, eid = eid,
                                                scene = scn }
            if perk ~= nil then out.node_n = out.node_n + 1 end
        end
    end)
    for _, pair in ipairs({ { "boxes", out.boxes }, { "props", out.props } }) do
        each(pair[1], function(e)
            local ap, g = ap_int(e.ap), guid_norm(e.guid)
            -- boxes may also carry the exact scene position (TreasureBoxPropDriver hook has no guid read)
            local p = pair[1] == "boxes" and vec3(e.pos) or nil
            if ap == nil or (g == nil and p == nil) then return end
            out.n[pair[1]] = out.n[pair[1]] + 1
            local rec = { ap = ap }
            if pair[1] == "props" then
                -- vanilla item ids (optional cross-check) + per-entry arming: armed = true, item_ids present and every
                -- id armable (PROP_ARMABLE_IDS); anything else = an ordinary (log-only unless the kind is armed) entry
                rec.ids = box_ids(e)
                if e.armed == true and rec.ids ~= nil then
                    -- xp_armed: the Storage Expander sub-mode's arming (item_ids = exactly its item id)
                    rec.armed, rec.xp_armed = true, true
                    for id in pairs(rec.ids) do
                        if not PROP_ARMABLE[id] then rec.armed = nil end
                        if id ~= SPECS.expander.item_id then rec.xp_armed = nil end
                    end
                    if rec.armed or rec.xp_armed then out.n.props_armed = out.n.props_armed + 1 end
                    if rec.xp_armed then out.xp_n = out.xp_n + 1 end
                end
                -- scene position (optional): the Storage Expander window's identity fallback
                local pp = vec3(e.pos)
                if pp ~= nil and g ~= nil then out.prop_pos[#out.prop_pos + 1] = { pos = pp, guid = g, rec = rec } end
            end
            if g ~= nil then put(pair[2], g, rec) end
            if p ~= nil then
                out.box_pos[#out.box_pos + 1] = { ap = ap, pos = p, ids = box_ids(e) }
                put(out.box_key, pos_key(p), { ap = ap, ids = box_ids(e) })  -- pickup-time re-check of a mark
            end
        end)
    end
    each("sims", function(e)
        local ap, mid = ap_int(e.ap), u32(e.mission_id)
        if ap == nil or mid == nil or mid == 0 then return end
        out.n.sims = out.n.sims + 1
        put(out.sims, mid, { ap = ap })
    end)
    each("rem_gifts", function(e)
        local ap, rid = ap_int(e.ap), u32(e.rem_id)
        if ap == nil or rid == nil or rid == 0 then return end
        out.n.rem_gifts = out.n.rem_gifts + 1
        put(out.rem, rid, { ap = ap })
    end)
    each("shuffled_item_ids", function(v)
        local id = u32(v)
        if id ~= nil and id ~= 0 and not out.shuffled[id] then
            out.shuffled[id] = true
            out.n.shuffled = out.n.shuffled + 1
        end
    end)
    out.vanilla_perks = {}                              -- owned node perk ids that stay vanilla (cap 64)
    if type(doc.vanilla_perk_ids) == "table" then
        for i = 1, math.min(#doc.vanilla_perk_ids, 64) do
            local id = u32(doc.vanilla_perk_ids[i])
            if id ~= nil and id ~= 0 then out.vanilla_perks[id] = true end
        end
    end
    -- primary weapon block (optional strict boolean): true = withhold the vanilla Pulse Carbine, false = vanilla,
    -- absent = nil
    if type(doc.primary_weapon_block) == "boolean" then out.pwb = doc.primary_weapon_block end
    out.scope = tostring(doc.slot) .. "|" .. tostring(doc.seed)   -- sims sticky-set identity
    return out
end

local function keys_clear(err)
    _keys, _keys_error = nil, err
end

local function load_keys()
    local open = S.env.open or io.open
    local ok, f = pcall(open, KEYS_PATH, "r")
    if not ok or f == nil then _keys_text = nil; keys_clear("missing"); return end
    local rok, data = pcall(function() local d = f:read(KEYS_MAX_READ + 1); f:close(); return d end)
    if not rok or type(data) ~= "string" then _keys_text = nil; keys_clear("unreadable"); return end
    if #data > KEYS_MAX_READ then _keys_text = nil; keys_clear("too_large"); return end
    if data ~= _keys_text then  -- changed: re-parse (else reuse the last parse, re-check age)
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
    -- sims sticky set: remember every listed sim; a conflicting ap / an ambiguous entry -> AMBIG
    if S.sim_scope ~= _keys.scope then S.sim_scope, S.sim_sticky = _keys.scope, {} end
    for mid, rec in pairs(_keys.sims) do
        local old = S.sim_sticky[mid]
        if rec == AMBIG or (old ~= nil and old ~= AMBIG and old.ap ~= rec.ap) then S.sim_sticky[mid] = AMBIG
        elseif old == nil then S.sim_sticky[mid] = { ap = rec.ap } end
    end
end

-- Frame-driven (entry do_poll, <= 2 Hz); reads the key file at most once per KEYS_PERIOD.
function M.poll()
    if not any_on() then return end
    local now = clock()
    if node_poll ~= nil then pcall(node_poll, now, false) end   -- node markers: camera sample (only with live markers)
    if _keys_t ~= nil and now >= _keys_t and now - _keys_t < KEYS_PERIOD then return end
    _keys_t = now
    local ok, err = pcall(load_keys)
    if not ok then keys_clear("load_error"); S.last_error = string.sub(tostring(err), 1, MAX_ERROR_LEN) end
    if node_poll ~= nil then pcall(node_poll, now, true) end    -- node markers: pending file (<= 1 / KEYS_PERIOD)
end

-- ---------------------------------------------------------------------------
-- containers / pickups / boxes (dispatched from the acquisition_observer + weapon_pickup_observer hooks)
-- ---------------------------------------------------------------------------
-- Returns kind, key, ap, match, ids, perk, eid (nil when no unique mapped entry; ids = vanilla item id set or nil; eid
-- = the entry's position id, the node display / marker identity).
local function container_match(spawn_id, pos, ctx)
    local k = _keys
    if spawn_id ~= nil then
        local e = k.spawn[spawn_id]
        if e ~= nil and e ~= AMBIG then return "container", spawn_id, e.ap, "spawn_id", e.ids, e.perk, e.eid end
        if e == AMBIG then return nil end
    end
    if ctx ~= nil then
        local m = PB[ctx]  -- a keyed box's drop, marked at its onItemDropEvent (M.box_pre)
        if m ~= nil then
            -- re-checked against the current key file: the same box entry (position key) with the same ap and ids
            local b = k.box_key[m.key]
            if b ~= nil and b ~= AMBIG and b.ap == m.ap and b.ids ~= nil then
                return "box", m.key, b.ap, "drop_context", b.ids
            end
        end
        local b = k.boxes[ctx]
        if b ~= nil and b ~= AMBIG then return "box", ctx, b.ap, "context_id" end
        local p = k.props[ctx]
        if p ~= nil and p ~= AMBIG then return "prop", ctx, p.ap, "context_id" end   -- drop-variant prop
    end
    if pos ~= nil then
        local hit, n, tol2 = nil, 0, POS_TOL * POS_TOL
        for _, e in ipairs(k.pos_list) do
            if spawn_id == nil or e.spawn_id == nil or e.spawn_id == spawn_id then
                local dx, dy, dz = pos[1] - e.pos[1], pos[2] - e.pos[2], pos[3] - e.pos[3]
                if dx * dx + dy * dy + dz * dz <= tol2 then
                    hit, n = e, n + 1
                    if n > 1 then break end
                end
            end
        end
        if n == 1 then return "container", pos_key(hit.pos), hit.ap, "position", hit.ids, hit.perk, hit.eid end
    end
    return nil
end

-- acquireItems PRE. obj = the hooked container (read here only); spawn_id / pos = the observer's reads.
function M.container_pre(obj, spawn_id, pos)
    if K.containers.state ~= "armed" then return end
    local ok, err = pcall(function()
        local now = clock()
        local d = caller_enter("container", now)
        W.container = nil                                 -- drop any previous window before any early return
        if _keys == nil or obj == nil then return end
        local ctx = ctx_guid(field(field(obj, "_ItemCore"), "_ContextID"))
        local kind, key, ap, match, ids, perk, eid = container_match(spawn_id, pos, ctx)
        if kind == nil then
            C.vanilla_no_key = C.vanilla_no_key + 1
            -- evidence for unmatched identities (drop ContextID, position); enemy filament drops are noise
            local tn = runtime_type(obj)
            local nk = ctx or spawn_id or (pos ~= nil and pos_key(pos)) or nil
            if nk ~= nil and tn ~= NOKEY_QUIET_TYPE and nokey_rate_ok(now) then
                local e = { t = ms(now), kind = "container", key = nk, ap = nil, match = "none", skipped = false,
                            log_only = false, reason = "no_key", type = tn }
                if tn == NODE_DROP_TYPE then
                    -- unkeyed node pickup (enemy / supply drop): name its node + spot (such pickups, keyed by a
                    -- ContextID only, must not be mistaken for the rewritten keyed one). Read before the TAKE.
                    e.perk_id = u32(field(field(field(obj, "_ContainerHandle"), "_Item"), "_PerkID"))
                    if pos ~= nil and nk ~= pos_key(pos) then e.pos = pos_key(pos) end
                end
                emit(e)
            end
            -- An unkeyed node drop (random chest / enemy drop) of a pooled, not-owned node gets the keyed node rule
            -- (pick_pre: replace with an owned node, else suppress; ap = nil -> no check). Fail-closed: any unreadable
            -- input / no fresh key file / owned / story perk = vanilla. Same inside and outside training sims.
            -- Only with a readable drop key (nk), so a keyed node spawn whose match failed
            -- (ambiguous / unreadable position) is never treated as a random drop.
            if nk ~= nil and tn == NODE_DROP_TYPE and _keys.vanilla_perks ~= nil then
                local up = u32(field(field(field(obj, "_ContainerHandle"), "_Item"), "_PerkID"))
                if up ~= nil and up ~= 0 and _keys.node_perks[up] and not _keys.vanilla_perks[up] and not STORY_PERK[up]
                    then
                    W.container = { kind = "container", key = nk or "unkeyed_node", ap = nil, match = "unkeyed_node",
                        ids = nil,
                                    perk = up, eid = nil, depth = d, t = now, used = false }
                end
            end
            return
        end
        W.container = { kind = kind, key = key, ap = ap, match = match, ids = ids, perk = perk, eid = eid, depth = d,
                        t = now, used = false, ctx = match == "drop_context" and ctx or nil }
    end)
    if not ok then fault("containers", err) end
end

-- TreasureBoxPropDriver.onItemDropEvent(via.GameObject) PRE: box-drop attribution (no time window).
-- pos = the driver's GameObject position, drv = the driver (args[2]), go = the via.GameObject argument (args[3]); all
-- read here only (acquisition_observer hands them over inside its PRE), never kept.
-- A box's drop is collected by its own drop container's acquireItems (app.Drop*ContainerObject; ~1.0 s after the drop
-- or much later), whose pickDropItem runs inside it; every drop container has a fresh ItemCore._ContextID, never the
-- box's catalog guid. onItemDropEvent is the driver's only method taking a GameObject, assumed to be the dropped
-- item's GameObject already bound to its context.
-- Rule: a box within POS_TOL of exactly one keyed box (with vanilla item ids) whose argument carries a drop container
-- component with a readable ContextID marks that ContextID: PB[ctx] = { key, ap }, event 'box_marked'.
-- container_match keys that container (match 'drop_context', re-checked against the current key file) whenever it is
-- collected, however late. One-shot: pick_pre drops the mark when it skips. No mark (argument unreadable, no drop
-- container, no ContextID or unverified read path) logs 'box_no_drop_object' | 'box_no_container' | 'box_no_context'
-- | 'box_link_unverified' and that box's drop stays vanilla (fail closed).
function M.box_pre(pos, drv, go)
    if K.containers.state ~= "armed" then return end
    local ok, err = pcall(function()
        local now = clock()
        if _keys == nil or pos == nil or _keys.box_pos == nil then return end
        local hit, n, tol2 = nil, 0, POS_TOL * POS_TOL
        for _, e in ipairs(_keys.box_pos) do
            local dx, dy, dz = pos[1] - e.pos[1], pos[2] - e.pos[2], pos[3] - e.pos[3]
            if dx * dx + dy * dy + dz * dz <= tol2 then
                hit, n = e, n + 1
                if n > 1 then break end
            end
        end
        if n ~= 1 or hit.ids == nil then return end  -- no vanilla item id = cannot match = vanilla
        local key, bx = pos_key(hit.pos), S.bx
        local why, comp, ctx = nil, nil, nil
        if bx.state ~= "armed" then why = "box_link_unverified"
        elseif go == nil then why = "box_no_drop_object"
        else
            for i = 1, #bx.types do                      -- the drop container component on the argument GameObject
                local st = bx.sys[i]
                if st ~= nil then
                    local cok, c = pcall(function() return bx.gc:call(go, st) end)
                    if cok and c ~= nil and bx.is_drop[runtime_type(c) or ""] then comp = c; break end
                end
            end
            if comp == nil then why = "box_no_container"
            else
                -- else the GameObject's own ItemCore (container not started yet)
                local core = field(comp, "_ItemCore")
                if core == nil and bx.core_sys ~= nil then
                    local cok, c = pcall(function() return bx.gc:call(go, bx.core_sys) end)
                    if cok then core = c end
                end
                ctx = ctx_guid(field(core, "_ContextID"))
                if ctx == nil then why = "box_no_context" end
            end
        end
        local e = { t = ms(now), kind = "box", key = ctx or key, ap = hit.ap, match = "drop_context", skipped = false,
                    log_only = false, reason = why or "box_marked", type = runtime_type(comp or go), pos = key }
        if ctx == nil then
            C.box_unlinked = C.box_unlinked + 1
            emit(e)
            return
        end
        local function addr(o)
            if o == nil then return nil end
            local aok, a = pcall(function() return o:get_address() end)
            if aok and type(a) == "number" and a ~= 0 then return a end
            return nil
        end
        local a1, a2 = addr(field(drv, "_DropItemData")), addr(field(comp, "_ContainerHandle"))
        if a1 ~= nil and a2 ~= nil then e.shared = a1 == a2 end
        bx.s = (bx.s or 0) + 1
        if PB[ctx] == nil then bx.n = bx.n + 1 end
        -- s = mark order; a re-fire with the same ContextID replaces it
        PB[ctx] = { key = key, ap = hit.ap, s = bx.s }
        while bx.n > BOX_MARK_CAP do                     -- capacity bound only: evict the oldest mark
            local old, os_ = nil, nil
            for c, m in pairs(PB) do
                if os_ == nil or m.s < os_ then old, os_ = c, m.s end
            end
            if old == nil then bx.n = 0; break end
            PB[old], bx.n = nil, bx.n - 1
        end
        C.box_marked = C.box_marked + 1
        emit(e)
    end)
    if not ok then fault("containers", err) end
end

-- acquireItems POST.
function M.container_post()
    if K.containers.state ~= "armed" then return end
    pcall(caller_exit, "container")
end

function M.container_window_open()
    return K.containers.state == "armed" and W.container ~= nil
end

-- Primary weapon block for the rack logic: true (withheld) | false (vanilla) | nil (another weapon, or no fresh key
-- file with the key: callers keep their own rule). Plain data read; no game call.
-- Primary weapon block: while the key file's primary_weapon_block is true, the Pulse Carbine drop inside a keyed
-- container window whose item_ids list it is skipped (no popup, no primary-slot swap). Other weapon drops stay with the
-- rack logic.
function M.primary_block(weapon_id)
    if weapon_id == nil or weapon_id ~= S.pw_id or _keys == nil then return nil end
    return _keys.pwb
end

-- Hacking-node replacement (NODE_REPLACE_MODE). Ownership = the rack rule's signal: the key file's vanilla_perk_ids
-- (runner: fresh observer enhance_levels perks with unlocked = true; AP unlockPerk / printer purchase set it, a vanilla
-- pickup does not; unknown/stale -> empty -> no candidate -> the skip stands).
-- Sorted owned node perk ids except `exclude` (the picked, unowned node).
local function owned_nodes(exclude)
    local out, vp = {}, _keys ~= nil and _keys.vanilla_perks or nil
    if vp == nil then return out end
    local keyed = _keys.node_perks or {}
    for id in pairs(vp) do
        if id ~= exclude and (NODE_PERK[id] or keyed[id]) and not STORY_PERK[id] then out[#out + 1] = id end
    end
    table.sort(out)
    return out
end

-- Deterministic 32-bit string hash (djb2, integer arithmetic only): same pickup key -> same choice after a reload
-- (while the owned set is unchanged).
local function key_hash(s)
    local h = 5381
    for i = 1, #s do h = (h * 33 + string.byte(s, i)) % TWO32 end
    return h
end

-- Inside pick_pre's pcall, for a keyed, unowned, matching node (perk = the _PerkInfo object, read here only).
-- Returns nil (no owned node) or { candidate = Y [, err] } (logged with the skip, which stays).
local function node_replace(perk, id, perk_id, key)
    local list = owned_nodes(perk_id)
    if #list == 0 then return nil end
    local y = list[(key_hash(tostring(key) .. "#" .. tostring(perk_id)) % #list) + 1]
    local r = { candidate = y }
    -- acquirePerk takes the node path (acquireActiveSkill) only for _ItemID == family 2943986455
    if id ~= NODE_FAMILY or u32(field(perk, "_ItemID")) ~= NODE_FAMILY then r.err = "perk_item_id" end
    return r
end

-- pickDropItem PRE (after the rack logic). info = the AcquisitionItemInfo arg (read here only). Returns true = skip.
function M.pick_pre(info)
    if K.containers.state ~= "armed" then return false end
    if W.container == nil then return false end  -- never a skip without an acquireItems window (boxes too)
    local ok, v = pcall(function()
        local now = clock()
        local w = live_window("container", now)
        if w == nil or w.used then return false end
        w.used = true                                       -- one-shot: acquireItems has one pickDropItem call
        if own_delivery() then clear_all(now); return false end
        if info == nil then
            ev(w.kind, w.key, w.ap, w.match, nil, nil, false, false, "item_unreadable", now)
            return false
        end
        local wi = field(info, "_WeaponInfo")
        if wi ~= nil then                                   -- weapon branch: the rack logic owns it
            local wid = u32(field(wi, "_ID"))
            if wid ~= nil and wid == S.pw_id and _keys ~= nil and _keys.pwb == true and w.ids ~= nil and w.ids[wid] then
                -- primary weapon block: the keyed Pulse Carbine container while the AP item is pooled + not unlocked
                if dedup_hit(w.key, now) then C.dedup = C.dedup + 1; return true end
                C.skipped = C.skipped + 1
                ev(w.kind, w.key, w.ap, w.match, wid, nil, true, false, "primary_weapon_block", now)
                return true
            end
            C.weapon_to_rack = C.weapon_to_rack + 1
            ev(w.kind, w.key, w.ap, w.match, u32(field(wi, "_ID")), nil, false, false, "weapon_to_rack", now)
            return false
        end
        local q = field(info, "_ItemQuantityInfo")
        local id, qty = u32(field(q, "_ID")), i32(field(q, "_Quantity"))
        local perk = field(info, "_PerkInfo")
        local perk_id = perk ~= nil and u32(field(perk, "_PerkID")) or nil
        if id == nil or qty == nil then
            ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "item_unreadable", now)
            return false
        end
        if id == 0 or qty <= 0 then return false end      -- the original grants nothing either
        -- a different item than the keyed vanilla reward: stay vanilla
        if w.ids ~= nil and not w.ids[id] then
            w.used = false                                -- keep the window: the keyed item may still follow
            ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "item_mismatch", now)
            return false
        end
        local why = refuse(id, perk_id)
        if why ~= nil then
            C.story_refused = C.story_refused + 1
            ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, why, now)
            return false
        end
        -- training sim: vanilla node pickup (no skip, no replace, no check)
        if w.perk ~= nil and ND.in_sim() then
            ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "training_sim", now, perk_id)
            return false
        end
        if w.perk ~= nil then  -- hacking-node rack rule: only an unowned matching node is skipped
            local ni = w.eid ~= nil and NI[w.eid] or nil
            if ni ~= nil then ni.taken = true end         -- marker: acquireItems already emptied this container
            if perk_id == nil then
                ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "perk_unreadable", now)
                return false
            end
            local rw = w.eid ~= nil and RW[w.eid] or nil
            if perk_id ~= w.perk and rw ~= nil and rw.x == w.perk and rw.y == perk_id then
                -- spawn-time display rewrite (NODE_DISPLAY_MODE armed): X's location showing owned node Y. The original
                -- grants Y natively; skipped = true = X withheld (the runner sends X's check, no placeholder because
                -- replaced_with_perk is set). Never a skip here.
                if dedup_hit(w.key, now) then C.dedup = C.dedup + 1; return false end
                C.node_replaced = C.node_replaced + 1
                ND.n.replaced = ND.n.replaced + 1
                emit({ t = ms(now), kind = w.kind, key = w.key, ap = w.ap, match = w.match, item_id = id, qty = qty,
                       skipped = true, log_only = false, reason = "display_replaced", perk_id = w.perk,
                       replaced_with_perk = perk_id, adopted = rw.adopted or nil })
                return false
            end
            if perk_id ~= w.perk then
                w.used = false                            -- keep the window: the keyed node may still follow
                ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "perk_mismatch", now, perk_id)
                return false
            end
            local vp = _keys ~= nil and _keys.vanilla_perks or nil
            if vp ~= nil and vp[perk_id] then
                ev(w.kind, w.key, w.ap, w.match, id, qty, false, false, "owned_vanilla", now, perk_id)
                return false
            end
        end
        if w.ctx ~= nil and PB[w.ctx] ~= nil then  -- one-shot: this box drop is withheld now
            PB[w.ctx], S.bx.n = nil, S.bx.n - 1
        end
        if dedup_hit(w.key, now) then C.dedup = C.dedup + 1; return true end
        local rep = nil
        -- own pcall: a fault here must keep the plain skip, not grant X
        if w.perk ~= nil and S.node_replace ~= "off" then
            local rok, rv = pcall(node_replace, perk, id, perk_id, w.key)
            if rok then rep = rv else rep = { err = "replace_fault" } end
        end
        C.skipped = C.skipped + 1
        emit({ t = ms(now), kind = w.kind, key = w.key, ap = w.ap, match = w.match, item_id = id, qty = qty,
               skipped = true, log_only = false, reason = "suppressed", perk_id = perk_id,
               replace_candidate = rep and rep.candidate, replace_error = rep and rep.err })
        return true
    end)
    if not ok then fault("containers", v); return false end
    return v == true
end

-- ---------------------------------------------------------------------------
-- Install helpers
-- ---------------------------------------------------------------------------
local function td_of(sdk_, names)
    for _, n in ipairs(names) do
        local ok, td = pcall(sdk_.find_type_definition, n)
        if ok and td ~= nil then return td end
    end
    return nil
end

-- Returns method definition, or nil + reason. Non-static, exact arity, param patterns, declaring type, reference-type
-- object params, and (spec.pin) the code pointer. Fails closed on any unreadable metadata.
local function resolve(sdk_, spec)
    local td = td_of(sdk_, spec.types)
    if td == nil then return nil, "type_unresolved" end
    local md = nil
    if spec.sig ~= nil then
        local ok, m = pcall(function() return td:get_method(spec.sig) end)
        if ok then md = m end
    end
    if md == nil then
        local ok, m = pcall(function() return td:get_method(spec.name) end)
        if ok then md = m end
    end
    if md == nil then return nil, "method_unresolved" end
    local ok, why = pcall(function()
        if md:is_static() ~= false then return "static" end
        if md:get_num_params() ~= #spec.params then return "arity" end
        local pts = md:get_param_types()
        for i, want in ipairs(spec.params) do
            if want ~= false then
                local n = full_name(pts and pts[i])
                if n == nil or string.find(n, want) == nil then return "param" .. i end
            end
        end
        for _, i in ipairs(spec.objects or {}) do
            local vok, vt = pcall(function() return pts[i]:is_value_type() end)
            if not (vok and vt == false) then return "param" .. i .. "_not_reference" end
        end
        local dn = full_name(md:get_declaring_type())
        if dn == nil or string.find(dn, spec.declaring) == nil then return "declaring_type" end
        if spec.pin ~= nil then
            local a = sdk_.to_int64(md:get_function())
            if a ~= spec.pin then return "code_pointer" end
        end
        return nil
    end)
    if not ok then return nil, "verify_error" end
    if why ~= nil then return nil, why end
    return md, nil
end

local function post_identity(retval) return retval end

local function hook(md, pre, post)
    return (pcall(S.sdk.hook, md, pre, post or post_identity))
end

local function active(kind)
    local s = K[kind].state
    return s == "armed" or s == "log_only"
end

local function prim(ptr)
    local ok, v = pcall(S.sdk.to_int64, ptr)
    if not ok then return nil end
    v = int(v)
    if v == nil then return nil end
    return v % TWO32
end

-- First ItemSlotInfo of an app.ItemSlotInfo[] -> id, qty (log-only evidence).
local function first_slot(arr)
    if arr == nil then return nil, nil end
    local ok, it = pcall(function() return arr:get_element(0) end)
    if not ok or it == nil then return nil, nil end
    return u32(field(it, "_ID")), i32(field(it, "_Quantity"))
end

-- IList (List`1 via _items/_size, or a plain array) -> up to cap elements, more (bool); nil when unreadable.
local function seq_items(coll, cap)
    if coll == nil then return nil end
    local arr, size = field(coll, "_items"), i32(field(coll, "_size"))
    if arr == nil or size == nil then
        local ok, s = pcall(function() return coll:get_size() end)
        if not ok or type(s) ~= "number" then return nil end
        arr, size = coll, s
    end
    if size < 0 or size > 4096 then return nil end
    local out = {}
    for i = 0, math.min(size, cap) - 1 do
        local ok, it = pcall(function() return arr:get_element(i) end)
        if not ok or it == nil then return nil end
        out[#out + 1] = it
    end
    return out, size > cap
end

-- ---------------------------------------------------------------------------
-- props: GetItemSettings.Param.triggerProcess window + acquireItemMain skip
-- ---------------------------------------------------------------------------
-- The props kind: a window opens around GetItemSettings.Param.triggerProcess (code pointer pinned) and
-- InventoryManager.acquireItemMain is skipped inside it only. A key file props entry with armed = true and item_ids
-- (every id in PROP_ARMABLE_IDS) acts as armed even while the kind is log_only; other items in its window stay vanilla.
local function trigger_body(args)
    local now = clock()
    local d = caller_enter("prop", now)
    W.prop = nil                                          -- drop any previous window before any early return
    local this = S.sdk.to_managed_object(args[2])
    if this == nil then return end
    local tn = runtime_type(this)
    local guid = ctx_guid(field(this, "_PropCoreContextID"))
    local e = guid ~= nil and _keys ~= nil and _keys.props[guid] or nil
    if e == AMBIG then e = nil end
    local match = e ~= nil and "context_id" or "none"
    -- per-entry arming: this entry acts as the armed kind while the kind is log_only
    local entry_armed = e ~= nil and e.armed == true and K.props.state == "log_only"
    if K.props.state == "log_only" then
        local id, qty = first_slot(field(this, "_Items"))
        ev_c("prop_trigger", guid, e and e.ap, match, id, qty, tn, SPECS.trigger.method, true, now)
        if not entry_armed then
            W.prop = { kind = "prop", key = guid, ap = e and e.ap, match = match, depth = d, t = now, log_only = true }
            return
        end
    end
    if tn == nil or string.find(tn, PARAM_PATTERN) == nil then return end
    if e == nil then
        if _keys ~= nil then
            C.vanilla_no_key = C.vanilla_no_key + 1
            if guid ~= nil and nokey_rate_ok(now) then
                ev("prop", guid, nil, "none", nil, nil, false, false, "no_key", now)
            end
        end
        return
    end
    W.prop = { kind = "prop", key = guid, ap = e.ap, match = "context_id", depth = d, t = now, used = false,
               ids = e.ids, entry_armed = entry_armed }
end

local function trigger_pre(args)
    if active("props") then
        local ok, err = pcall(trigger_body, args)
        if not ok then fault("props", err) end
    end
    return S.call_original
end

local function trigger_post(retval)
    if active("props") then pcall(caller_exit, "prop") end
    return retval
end

local function item_main_body(args, now)
    local w = live_window("prop", now)
    if w == nil then return false end
    if own_delivery() then clear_all(now); return false end  -- our weapon delivery (acquireItem -> acquireItemMain)
    local info = S.item_main_obj and S.sdk.to_managed_object(args[3]) or nil
    local q = field(info, "_ItemQuantityInfo")
    local id, qty = u32(field(q, "_ID")), i32(field(q, "_Quantity"))
    if w.log_only then
        ev("prop", w.key, w.ap, w.match, id, qty, false, true, "log_only", now)
        return false
    end
    if info == nil or id == nil or qty == nil then
        ev("prop", w.key, w.ap, w.match, id, qty, false, false, "item_unreadable", now)
        return false
    end
    if field(info, "_WeaponInfo") ~= nil then
        ev("prop", w.key, w.ap, w.match, id, qty, false, false, "weapon_branch", now)
        return false
    end
    if id == 0 or qty <= 0 then return false end
    local perk = field(info, "_PerkInfo")
    local why = refuse(id, perk ~= nil and u32(field(perk, "_PerkID")) or nil)
    if why ~= nil then
        C.story_refused = C.story_refused + 1
        ev("prop", w.key, w.ap, w.match, id, qty, false, false, why, now)
        return false
    end
    -- the entry names its vanilla item(s): any other item is vanilla
    if w.ids ~= nil and not w.ids[id] then
        ev("prop", w.key, w.ap, w.match, id, qty, false, false, "item_mismatch", now)
        return false
    end
    if w.entry_armed and not (_keys ~= nil and _keys.shuffled[id]) then   -- per-entry arming: only a pooled item
        ev("prop", w.key, w.ap, w.match, id, qty, false, false, "not_shuffled", now)
        return false
    end
    local verdict = w.entry_armed and "entry_armed" or true
    if dedup_hit(w.key .. "#" .. tostring(id), now) then C.dedup = C.dedup + 1; return verdict end
    C.skipped = C.skipped + 1
    ev("prop", w.key, w.ap, w.match, id, qty, true, false, w.entry_armed and "entry_armed" or "suppressed", now)
    return verdict
end

local function item_main_pre(args)
    if W.prop == nil and W.expander ~= nil and active("props") then return S.xp.item_main_pre(args) end
    if W.prop == nil or not active("props") then return S.call_original end   -- fast path: no prop window
    local ok, skip = pcall(item_main_body, args, clock())
    if not ok then fault("props", skip); return S.call_original end
    if skip == true and K.props.state == "armed" then return S.skip_original end
    if skip == "entry_armed" and K.props.state == "log_only" then return S.skip_original end  -- per-entry arming
    return S.call_original
end

local function set_ctx_pre(args)
    if K.props.state == "log_only" then
        pcall(function()
            local now = clock()
            local guid = S.set_ctx_obj and ctx_guid(S.sdk.to_managed_object(args[3])) or nil
            local e = guid ~= nil and _keys ~= nil and _keys.props[guid] or nil
            if e == AMBIG then e = nil end
            ev_c("set_get_item_context_id", guid, e and e.ap, e and "context_id" or "none", nil, nil,
                 "app.MapDataManager", SPECS.set_ctx.method, W.prop ~= nil, now)
        end)
    end
    return S.call_original
end

local function install_props(sdk_)
    local k = K.props
    if not k.on then return end
    local tmd, twhy = resolve(sdk_, SPECS.trigger)
    local imd, iwhy = resolve(sdk_, SPECS.item_main)
    S.item_main_obj = imd ~= nil
    if k.log_only then
        local n = 0
        local smd = resolve(sdk_, SPECS.set_ctx)
        if smd ~= nil then
            local vok, vt = pcall(function() return smd:get_param_types()[1]:is_value_type() end)
            S.set_ctx_obj = vok and vt == false
            if hook(smd, set_ctx_pre) then n = n + 1 end
        end
        local th = tmd ~= nil and hook(tmd, trigger_pre, trigger_post)
        if th then n = n + 1 end
        if th and imd ~= nil and hook(imd, item_main_pre) then n = n + 1; S.item_main_hooked = true end
        if n == 0 then k.state, k.blocker = "unverified", "no_log_hook_verified"; return end
        k.state = "log_only"
        if tmd == nil then k.blocker = "trigger_process_" .. tostring(twhy)
        elseif imd == nil then k.blocker = "acquire_item_main_" .. tostring(iwhy)
        else k.blocker = nil end
        return
    end
    if tmd == nil then k.state, k.blocker = "unverified", "trigger_process_" .. tostring(twhy); return end
    if imd == nil then k.state, k.blocker = "unverified", "acquire_item_main_" .. tostring(iwhy); return end
    if hook(tmd, trigger_pre, trigger_post) and hook(imd, item_main_pre) then
        k.state, k.blocker = "armed", nil
        S.item_main_hooked = true
    else
        k.state, k.blocker = "unverified", "hook_failed"
    end
end

-- ---------------------------------------------------------------------------
-- sims: MissionManager.applyReward PRE
-- ---------------------------------------------------------------------------
local function mission_of(unit) return u32(field(field(unit, "ID"), "Hash")) end

-- sims: MissionManager.applyReward PRE for a keyed mission id, once per boot. Armed, it empties rewardItems and lets
-- the original run, so the goals are marked paid and later clears pay the repeat rewards. A failed drain skips the call
-- instead (the goals stay unpaid and the next clear withholds again).
local function sim_body(args, now)
    local this = S.sdk.to_managed_object(args[2])
    if this == nil then return false end
    local cand = { CurrentData = mission_of(pfield(this, "CurrentData")),
                   lastData = mission_of(pfield(this, "lastData")),
                   CurrentObserver = mission_of(pfield(pfield(this, "CurrentObserver"), "CurrentData")) }
    local key = string.format("current=%s;last=%s;observer=%s", tostring(cand.CurrentData),
                              tostring(cand.lastData), tostring(cand.CurrentObserver))
    local list = pfield(this, "rewardItems")
    local items, more = seq_items(list, SIM_ITEMS_CAP)
    local rows = {}
    for i, it in ipairs(items or {}) do rows[i] = { u32(field(it, "_ID")), i32(field(it, "_Quantity")) } end
    -- events keyed by the mission id; field 'candidates' = all three candidate ids
    local function sev(k, ap, match, id, qty, skipped, reason)
        ev("sim", k, ap, match, id, qty, skipped, false, reason, now)
        _ring[_count].candidates = key
    end
    local mid = cand[S.sim_field]
    if mid == nil then sev(nil, nil, "none", nil, nil, false, "mission_id_unreadable"); return false end
    if _keys == nil then return false end                 -- no valid suppress key file: vanilla, no event
    local e, match = _keys.sims[mid], "mission_id"
    if e == nil then e, match = S.sim_sticky[mid], "mission_id_sticky" end
    local k = tostring(mid)
    if e == nil or e == AMBIG then
        C.vanilla_no_key = C.vanilla_no_key + 1
        sev(k, nil, "none", nil, nil, false, e == AMBIG and "ambiguous_key" or "no_key")
        return false
    end
    if _sim_done[mid] then sev(k, e.ap, match, nil, nil, false, "already_suppressed"); return false end
    if own_delivery() then return false end
    if items == nil or more then sev(k, e.ap, match, nil, nil, false, "reward_items_unreadable"); return false end
    if #rows == 0 then sev(k, e.ap, match, nil, nil, false, "no_reward_items"); return false end  -- one-shot kept
    for _, r in ipairs(rows) do
        if r[1] == nil or r[2] == nil then
            sev(k, e.ap, match, r[1], r[2], false, "reward_items_unreadable")
            return false
        end
        local why = refuse(r[1])
        if why ~= nil then
            C.story_refused = C.story_refused + 1
            sev(k, e.ap, match, r[1], r[2], false, why)
            return false
        end
    end
    C.skipped = C.skipped + 1
    -- withhold: drain the list and run the original (goals marked paid); else skip the whole call
    local drained = pcall(function() list:call("Clear") end) and i32(field(list, "_size")) == 0
    -- one-shot spent only once the goals are marked paid; a skipped call leaves them unpaid -> the next clear withholds
    -- again
    if drained then _sim_done[mid] = true end
    local reason = drained and "suppressed" or "suppressed_skip"
    for _, r in ipairs(rows) do sev(k, e.ap, match, r[1], r[2], true, reason) end
    return not drained
end

local function sim_pre(args)
    if not active("sims") then return S.call_original end
    local ok, skip = pcall(sim_body, args, clock())
    if not ok then fault("sims", skip); return S.call_original end
    if skip == true and K.sims.state == "armed" then return S.skip_original end
    return S.call_original
end

local SIM_FIELD_OWNER = { CurrentData = "app.MissionManager", lastData = "app.MissionManager",
                          CurrentObserver = "app.MissionManager" }

local function sim_field_ok(sdk_, name)
    if SIM_FIELD_OWNER[name] == nil then return false end
    local ok, good = pcall(function()
        local td = sdk_.find_type_definition("app.MissionManager")
        if td == nil then return false end
        return td:get_field(name) ~= nil or td:get_field("<" .. name .. ">k__BackingField") ~= nil
    end)
    return ok and good == true
end

local function install_sims(sdk_)
    local k = K.sims
    if not k.on then return end
    local md, why = resolve(sdk_, SPECS.apply_reward)
    if md == nil then k.state, k.blocker = "unverified", "apply_reward_" .. tostring(why); return end
    if S.sim_field == nil then k.state, k.blocker = "unverified", "sim_mission_id_unverified"; return end
    if not sim_field_ok(sdk_, S.sim_field) then
        k.state, k.blocker = "unverified", "sim_mission_id_field_unresolved"; return
    end
    if not hook(md, sim_pre) then k.state, k.blocker = "unverified", "hook_failed"; return end
    k.state, k.blocker = "armed", nil
end

-- ---------------------------------------------------------------------------
-- rem_gift: hand-in caller window + Cabin Coin acquireInventoryItemMain
-- ---------------------------------------------------------------------------
local function gift_rem_id(this)
    local v = u32(pfield(this, "GiftItem"))
    if v == nil or v == 0 then v = u32(field(field(this, "_NowSelectedGiftInfo"), "_GiftItemID")) end
    if v == 0 then return nil end
    return v
end

local function cand_pre(i)
    local c = REM_CANDIDATES[i]
    return function(args)
        if active("rem_gift") then
            local ok, err = pcall(function()
                local now = clock()
                local st = CAND[i]
                if st.depth > 0 and (now < st.t or now - st.t > CAND_LIVE) then st.depth = 0 end
                st.depth, st.t = st.depth + 1, now
                local this = nil
                if c.gift or not st.seen then this = S.sdk.to_managed_object(args[2]) end
                if c.gift and this ~= nil then
                    local rid = gift_rem_id(this)
                    if rid ~= nil then st.rem_id = rid end
                end
                if not st.seen then
                    st.seen = true
                    ev_c("first_pre", st.rem_id and tostring(st.rem_id) or nil, nil, "none", nil, nil,
                         runtime_type(this), c.method, true, now)
                end
                if c.name == "onGiftCutScenePlayEnd" then
                    HW = { t = now, used = false }  -- window mode
                elseif c.name == "openGiftResultUI" then
                    HW = nil
                end
                if c.method == S.rem_caller and K.rem_gift.state == "armed" then
                    local d = caller_enter("rem", now)
                    local rid = st.rem_id
                    local e = rid ~= nil and _keys ~= nil and _keys.rem[rid] or nil
                    if e ~= nil and e ~= AMBIG then
                        W.rem = { kind = "rem_gift", key = tostring(rid), ap = e.ap, match = "rem_id", depth = d,
                                  t = now, used = false }
                    elseif _keys ~= nil then
                        C.vanilla_no_key = C.vanilla_no_key + 1
                    end
                end
            end)
            if not ok then fault("rem_gift", err) end
        end
        return S.call_original
    end
end

local function cand_post(i)
    local c = REM_CANDIDATES[i]
    return function(retval)
        if active("rem_gift") then
            pcall(function()
                local st = CAND[i]
                if st.depth > 0 then st.depth = st.depth - 1 end
                if c.method == S.rem_caller and K.rem_gift.state == "armed" then caller_exit("rem") end
            end)
        end
        return retval
    end
end

-- acquireInventoryItemMain PRE (popup_capture_observer's hook, or our own while popup capture is off).
-- Returns a PreHookResult to use, or nil = pass through (every non-Cabin-Coin call, every call outside a window).
function M.inventory_pre(sdk_, args)
    if not active("rem_gift") or args == nil then return nil end
    local ok, r = pcall(function()
        local id = prim(args[3])
        if id ~= CABIN_COIN then return nil end
        local q = prim(args[4])
        local qty = q ~= nil and i32(q) or nil
        local now = clock()
        if S.rem_caller == nil then
            -- window mode: the first Cabin Coin acquire inside onGiftCutScenePlayEnd..openGiftResultUI (<= 1.0 s) is
            -- the hand-in reward. REM identity is not readable (Ch05000GiftInfo._GiftItemID is the reward), so this
            -- needs the key file's rem_all_in_slot (every REM hand-in location is in the slot); otherwise never
            -- skipped.
            local h = HW
            if h == nil then return nil end
            if now < h.t or now - h.t > HANDIN_WINDOW_MAX then
                HW = nil
                C.window_expired = C.window_expired + 1
                ev("rem_gift", "any_handin", nil, "none", nil, nil, false, false, "window_expired", now)
                return nil
            end
            if h.used then return nil end
            if own_delivery() then clear_all(now); return nil end
            h.used = true
            if _keys == nil or _keys.rem_all ~= true then
                C.vanilla_no_key = C.vanilla_no_key + 1
                ev("rem_gift", "any_handin", nil, "none", id, qty, false, false, "rem_not_all_in_slot", now)
                return nil
            end
            local why = refuse(id)
            if why ~= nil then
                C.story_refused = C.story_refused + 1
                ev("rem_gift", "any_handin", nil, "handin_window", id, qty, false, false, why, now)
                return nil
            end
            C.skipped = C.skipped + 1
            ev("rem_gift", "any_handin", nil, "handin_window", id, qty, true, false, "suppressed", now)
            return S.skip_original
        end
        local w = live_window("rem", now)
        if w == nil or w.used then return nil end           -- outside the hand-in window: never gated
        if own_delivery() then clear_all(now); return nil end
        w.used = true
        local why = refuse(id)
        if why ~= nil then
            C.story_refused = C.story_refused + 1
            ev("rem_gift", w.key, w.ap, w.match, id, qty, false, false, why, now)
            return nil
        end
        if dedup_hit(w.key, now) then C.dedup = C.dedup + 1; return S.skip_original end
        C.skipped = C.skipped + 1
        ev("rem_gift", w.key, w.ap, w.match, id, qty, true, false, "suppressed", now)
        return S.skip_original
    end)
    if not ok then fault("rem_gift", r); return nil end
    return r
end

local function own_inv_pre(args)
    local r = M.inventory_pre(S.sdk, args)
    if r ~= nil then return r end
    return S.call_original
end

-- rem_gift: the Cabin Coin (701076331) acquireInventoryItemMain inside the hand-in caller's window only. The hand-in
-- does not name the Earth Memory, so without REM_HANDIN_CALLER it skips only when the key file has rem_all_in_slot.
local function install_rem(sdk_, hosts)
    local k = K.rem_gift
    if not k.on then return end
    local caller = S.rem_caller
    local cidx = nil
    for i, c in ipairs(REM_CANDIDATES) do if c.method == caller then cidx = i end end
    local window_mode = cidx == nil  -- no verified caller: hand-in window mode (needs key rem_all_in_slot)
    if hosts.popup_enabled == true then
        if hosts.popup_inventory ~= true then
            k.state, k.blocker = "unverified", "popup_inventory_hook_unarmed"; return
        end
    else
        local md, why = resolve(sdk_, SPECS.inv_main)
        if md == nil then k.state, k.blocker = "unverified", "acquire_inventory_item_main_" .. tostring(why); return end
        if not hook(md, own_inv_pre) then k.state, k.blocker = "unverified", "hook_failed"; return end
    end
    local n, caller_hooked, n_window = 0, false, 0
    for i, c in ipairs(REM_CANDIDATES) do
        local wm = window_mode and (c.name == "onGiftCutScenePlayEnd" or c.name == "openGiftResultUI")
        if i == cidx or wm then
            local md = resolve(sdk_, c)
            if md ~= nil and hook(md, cand_pre(i), cand_post(i)) then
                CAND[i].armed = true
                n = n + 1
                if i == cidx then caller_hooked = true end
                if wm then n_window = n_window + 1 end
            end
        end
    end
    if window_mode then
        if n_window == 2 then k.state, k.blocker = "armed", nil
        else k.state, k.blocker = "unverified", "rem_handin_window_unhooked" end
    elseif caller_hooked then
        k.state, k.blocker = "armed", nil
    else
        k.state, k.blocker = "unverified", "rem_handin_caller_unhooked"
    end
end

-- ---------------------------------------------------------------------------
-- Hacking-node display rewrite at spawn (NODE_DISPLAY_MODE) + node markers. Every game read / write runs inside the
-- startDropItemEffect PRE (game-called, in-frame); the only read outside a hook is the camera position sample in
-- M.poll (frame-driven, read-only, only while a marker can be drawn); M.frame draws only.
-- ---------------------------------------------------------------------------
local function tfield(td, fn, pat)          -- td's non-static field fn whose type name matches pat -> its type def
    local ok, ftd = pcall(function()
        if td == nil then return nil end
        local f = td:get_field(fn)
        if f == nil or f:is_static() ~= false then return nil end
        local t = f:get_type()
        local n = full_name(t)
        if n == nil or string.find(n, pat) == nil then return nil end
        return t
    end)
    if ok then return ftd end
    return nil
end

local function field_td(sdk_, tn, fn, pat) return tfield(td_of(sdk_, { tn }), fn, pat) end

local function tmethod(td, sig, name, nparams, p1)   -- non-static method with nparams params (first matching p1)
    local ok, md = pcall(function()
        if td == nil then return nil end
        local m = td:get_method(sig)
        if m == nil then m = td:get_method(name) end
        if m == nil or m:is_static() ~= false or m:get_num_params() ~= nparams then return nil end
        if p1 ~= nil and string.find(full_name(m:get_param_types()[1]) or "", p1) == nil then return nil end
        return m
    end)
    if ok then return md end
    return nil
end

local function obj_pos(obj)                 -- component -> GameObject -> Transform -> position, or nil
    local md = ND.pos_md
    if md == nil or obj == nil then return nil end
    local go = md[1]:call(obj)
    if go == nil then return nil end
    local tr = md[2]:call(go)
    if tr == nil then return nil end
    local v = md[3]:call(tr)
    if v == nil then return nil end
    local x, y, z = v.x, v.y, v.z
    if not (finite(x) and finite(y) and finite(z)) then return nil end
    return { x, y, z }
end

-- ---------------------------------------------------------------------------
-- Storage Expander window: the 5 sm72_045_10 props grant from sm72_045_10PropDriver.onDemoTriggerEvent, outside any
-- GetItemSettings window, so its PRE opens its own window bounded to that call. One table built by one function: the
-- main chunk is at Lua's 200-local limit, so this sub-mode adds no top-level local. State is plain data (mode, state,
-- blocker); the window itself is W.expander (caller 'expander').
-- ---------------------------------------------------------------------------
S.xp = (function()
    -- Storage Expander mode: off | log_only | armed
    local XP = { mode = "armed", state = "off", blocker = nil, seen = {}, quiet = 0 }
    local item_id = SPECS.expander.item_id

    -- key file match -> entry, event key, match ('context_id' | 'position' | 'none')
    local function match(guid, p)
        if _keys == nil then return nil, guid, "none" end
        local e = guid ~= nil and _keys.props[guid] or nil
        if e ~= nil and e ~= AMBIG then return e, guid, "context_id" end
        if p ~= nil then
            local hit, n, tol2 = nil, 0, POS_TOL * POS_TOL
            for _, r in ipairs(_keys.prop_pos) do
                local dx, dy, dz = p[1] - r.pos[1], p[2] - r.pos[2], p[3] - r.pos[3]
                if dx * dx + dy * dy + dz * dz <= tol2 then hit, n = r, n + 1 end
            end
            if n == 1 then return hit.rec, hit.guid, "position" end
        end
        return nil, guid, "none"
    end

    local function pre_body(args)
        local now = clock()
        local d = caller_enter("expander", now)
        -- nested / recursive call: only the outermost PRE opens and only its POST closes (caller_exit keeps a window
        -- whose depth is below the exiting depth), so the outer window stays live for the rest of the outer call
        if d > 1 then return end
        W.expander = nil                                  -- drop any previous window before any early return
        local this = S.sdk.to_managed_object(args[2])
        if this == nil then return end
        local tn = runtime_type(this)
        if tn == nil or string.find(tn, SPECS.expander.declaring) == nil then return end
        -- DriverBase.get_Core (field path not verified; evidence + key)
        local core = pfield(this, "Core")
        if core == nil then core = field(this, "_Core") end
        local guid = ctx_guid(pfield(core, "_ContextID")) or ctx_guid(pfield(core, "ContextID"))
        local pok, p = pcall(obj_pos, this)
        if not pok then p = nil end
        local e, key, m = match(guid, p)
        if key == nil and p ~= nil then key = pos_key(p) end
        -- onDemoTriggerEvent fires every frame while the pickup demo plays: one event per prop per demo (quiet > 2 s)
        local qk = tostring(key) .. "|" .. tostring(m)
        local last = XP.seen[qk]
        XP.seen[qk] = now
        if last == nil or now - last > 2 then
            emit({ t = ms(now), kind = "candidate", key = key, ap = e and e.ap, match = m, skipped = false,
                log_only = true,
                   reason = "expander_trigger", type = tn, method = SPECS.expander.method, in_flight = true,
                   ctx = guid, pos = p and pos_key(p) or nil, trigger = prim(args[3]) })
        else
            XP.quiet = XP.quiet + 1
        end
        W.expander = { kind = "prop", key = key, ap = e and e.ap, match = m, depth = d, t = now, ids = e and e.ids,
                       armed = e ~= nil and e.xp_armed == true, log_only = XP.state ~= "armed" }
    end

    -- the inner acquireItemMain inside the window -> "skip" | false (decision event for the Storage Expander id only)
    local function item_body(args, now)
        local w = live_window("expander", now)
        if w == nil then return false end
        if own_delivery() then clear_all(now); return false end
        local info = S.item_main_obj and S.sdk.to_managed_object(args[3]) or nil
        local q = field(info, "_ItemQuantityInfo")
        local id, qty = u32(field(q, "_ID")), i32(field(q, "_Quantity"))
        if id ~= nil and id ~= item_id then return false end   -- any other item: untouched, no event
        local why = nil
        if info == nil or id == nil or qty == nil then why = "item_unreadable"
        elseif qty <= 0 or field(info, "_WeaponInfo") ~= nil then why = "not_an_item"
        elseif w.ap == nil then why = "no_key"
        elseif not w.armed then why = "entry_not_armed"
        elseif w.ids ~= nil and not w.ids[id] then why = "item_mismatch"
        else
            why = refuse(id, nil)
            if why == nil and not (_keys ~= nil and _keys.shuffled[id]) then why = "not_shuffled" end
        end
        if why ~= nil then
            ev("prop", w.key, w.ap, w.match, id, qty, false, w.log_only, why, now)
            return false
        end
        if w.log_only then
            ev("prop", w.key, w.ap, w.match, id, qty, false, true, "would_skip", now)
            return false
        end
        if dedup_hit(tostring(w.key) .. "#" .. tostring(id), now) then C.dedup = C.dedup + 1; return "skip" end
        C.skipped = C.skipped + 1
        ev("prop", w.key, w.ap, w.match, id, qty, true, false, "expander_armed", now)
        return "skip"
    end

    local function disable(err)                           -- contain: only this sub-mode stops, the props kind stays
        XP.state, XP.blocker = "unverified", "hook_error"
        W.expander = nil
        S.last_error = string.sub("expander: " .. tostring(err), 1, MAX_ERROR_LEN)
    end

    local function on() return (XP.state == "log_only" or XP.state == "armed") and active("props") end

    function XP.pre(args)
        if on() then
            local ok, err = pcall(pre_body, args)
            if not ok then disable(err) end
        end
        return S.call_original
    end

    function XP.post(retval)
        if on() then pcall(caller_exit, "expander") end
        return retval
    end

    function XP.item_main_pre(args)
        if not on() then return S.call_original end
        local ok, v = pcall(item_body, args, clock())
        if not ok then disable(v); return S.call_original end
        if v == "skip" and XP.state == "armed" then return S.skip_original end
        return S.call_original
    end

    -- after install_props: needs the props kind active with its acquireItemMain hook (S.item_main_hooked)
    function XP.install(sdk_)
        if XP.mode == "off" or not K.props.on then XP.state, XP.blocker = "off", nil; return end
        if not active("props") or not S.item_main_hooked then
            XP.state, XP.blocker = "unverified", "props_item_main_unhooked"; return
        end
        local md, why = resolve(sdk_, SPECS.expander)
        if md == nil then XP.state, XP.blocker = "unverified", "on_demo_trigger_event_" .. tostring(why); return end
        -- position chain (= install_node_display); evidence / fallback
        if ND.pos_md == nil then
            local pm = {}
            for i, p in ipairs(POS_SPECS) do pm[i] = tmethod(td_of(sdk_, { p[1] }), p[2], p[3], 0) end
            if pm[1] ~= nil and pm[2] ~= nil and pm[3] ~= nil then ND.pos_md = pm end
        end
        if not hook(md, XP.pre, XP.post) then XP.state, XP.blocker = "unverified", "hook_failed"; return end
        XP.state, XP.blocker = XP.mode, nil
    end

    function XP.block()
        return { mode = XP.mode, state = XP.state, blocker = XP.blocker, armed = _keys ~= nil and _keys.xp_n or 0,
                 quiet = XP.quiet, __order = { "mode", "state", "blocker", "armed", "quiet" } }
    end

    return XP
end)()

-- The one keyed entry within POS_TOL of pos (any kind, as container_match does without a spawn id), if it is a node
-- key.
-- Training-sim state from the host (weapon_pickup_observer.training_sim); unreadable / unknown = false = no sim.
function ND.in_sim()
    if ND.sim_fn == nil then return false end
    local ok, v = pcall(ND.sim_fn)
    return ok and v == true
end

local function node_entry(pos)
    local hit, n, tol2 = nil, 0, POS_TOL * POS_TOL
    for _, e in ipairs(_keys.pos_list) do
        local dx, dy, dz = pos[1] - e.pos[1], pos[2] - e.pos[2], pos[3] - e.pos[3]
        if dx * dx + dy * dy + dz * dz <= tol2 then
            hit, n = e, n + 1
            if n > 1 then return nil end            -- ambiguous here = ambiguous at pickup = vanilla: never rewrite
        end
    end
    if hit == nil or hit.perk == nil or hit.eid == nil then return nil end
    if hit.spawn_id ~= nil and _keys.spawn[hit.spawn_id] == AMBIG then return nil end
    return hit
end

local function cap_put(map, count, cap, key, rec)  -- Returns the new count; evicts the oldest (.t) entry when full
    if map[key] == nil then
        if count >= cap then
            local old, ot = nil, nil
            for k, v in pairs(map) do if ot == nil or v.t < ot then old, ot = k, v.t end end
            if old ~= nil then map[old] = nil; count = count - 1 end
        end
        count = count + 1
    end
    map[key] = rec
    return count
end

local function ev_d(reason, e, x, y, err, holder, now, log_only)
    if ND_EV[e.eid] == nil then
        if ND_EV_n >= 256 then ND_EV, ND_EV_n = {}, 0 end
        ND_EV_n = ND_EV_n + 1
    end
    ND_EV[e.eid] = now
    emit({ t = ms(now), kind = "container", key = e.eid, ap = e.ap, match = "position", item_id = NODE_FAMILY,
           skipped = false, log_only = log_only == true, reason = reason, perk_id = x, replace_candidate = y,
           replace_error = err, holder = holder })
end

-- Armed write (item = the spawned container's ItemContainerData.ItemInfo, read in this hook only). Cache first: with
-- the cache gone a failed _PerkID write leaves X (rebuilt as X: the plain skip); never _PerkID = Y with X's cache.
-- Returns err|nil
local function display_write(item, x, y)
    if not pcall(function() ND.set_acq:call(item, nil) end) then return "cache_clear_failed" end
    local ok, cur = pcall(function() return ND.get_acq:call(item) end)
    if not ok or cur ~= nil then return "cache_readback" end
    if not pcall(function() item:set_field("_PerkID", y) end) then return "set_failed" end
    if u32(field(item, "_PerkID")) ~= y then
        pcall(function() item:set_field("_PerkID", x) end)
        return "readback"
    end
    return nil
end

-- Prompt holder: its start()/onEntryContext copy _PerkID into _SkillID; patch an already started one (X -> Y).
local function holder_patch(this, x, y)
    if ND.holder ~= "armed" then return ND.holder end
    local h = field(this, "_WeaponInspectArea")
    if h == nil then return "absent" end
    local cur = u32(field(h, "_SkillID"))
    if cur == y then return "already" end
    if cur ~= x then return (cur == nil or cur == 0) and "not_started" or "other" end
    if not pcall(function() h:set_field("_SkillID", y) end) or u32(field(h, "_SkillID")) ~= y then
        pcall(function() h:set_field("_SkillID", x) end)
        return "write_failed"
    end
    -- Y owned: no "New" tag (rack rule)
    if ND.holder_acq then pcall(function() h:set_field("_IsAcquired", true) end) end
    return "patched"
end

local function node_spawn(args)
    local now = clock()
    ND.n.spawns = ND.n.spawns + 1
    local this = S.sdk.to_managed_object(args[2])
    if this == nil then return end
    local item = field(field(this, "_ContainerHandle"), "_Item")
    if item == nil then return end                              -- empty container: the game calls again next frame
    if u32(field(item, "_ItemID")) ~= NODE_FAMILY then return end
    local perk = u32(field(item, "_PerkID"))
    if perk == nil or perk == 0 then return end
    local pos = obj_pos(this)
    if pos == nil then return end
    local e = node_entry(pos)
    if e == nil then return end                                 -- unkeyed node drop (enemy / arena / other): vanilla
    ND.n.keyed = ND.n.keyed + 1
    local eid, x = e.eid, e.perk
    NI_n = cap_put(NI, NI_n, NODE_INST_CAP, eid, { pos = pos, x = x, t = now, taken = false, escn = e.scene })
    if STORY_PERK[x] or STORY_PERK[perk] then return end
    local vp = _keys.vanilla_perks or {}
    if vp[x] then return end                                    -- owned X: vanilla, no marker (M.frame checks it too)
    local last = ND_EV[eid]
    local quiet = last ~= nil and now >= last and now - last < NODE_EVENT_GAP
    local log_only = ND.state ~= "armed"
    if perk == x then
        local list = owned_nodes(x)
        if #list == 0 then  -- no owned node: the pickup skip + placeholder rule applies
            if not quiet then ev_d("display_no_owned", e, x, nil, nil, nil, now, log_only) end
            return
        end
        local y = list[(key_hash(eid .. "#" .. tostring(x)) % #list) + 1]
        if log_only then
            ND.n.candidates = ND.n.candidates + 1
            if not quiet then ev_d("display_candidate", e, x, y, nil, nil, now, true) end
            return
        end
        local err = display_write(item, x, y)
        if err ~= nil then
            ND.n.failed = ND.n.failed + 1
            ev_d("display_failed", e, x, y, err, nil, now, false)
            return
        end
        RW_n = cap_put(RW, RW_n, NODE_REWRITE_CAP, eid, { x = x, y = y, t = now, adopted = false })
        ND.n.rewritten = ND.n.rewritten + 1
        ev_d("display_rewritten", e, x, y, nil, holder_patch(this, x, y), now, false)
        return
    end
    if not NODE_PERK[perk] and not _keys.node_perks[perk] then return end
    local rw = RW[eid]
    if rw ~= nil and rw.x == x and rw.y == perk then           -- our rewrite again (container data restored this boot)
        rw.t = now
        if not quiet then ev_d("display_kept", e, x, perk, nil, nil, now, log_only) end
        return
    end
    -- An owned node at an unowned X spot whose check is pending: presumably our rewrite persisted in the container's
    -- save data across a game restart (the gate's memory is gone) -> still X's location. A swap leftover adopted in the
    -- ~1 s before the pending list drops X only re-sends X's (idempotent) check.
    if vp[perk] and ND.pending[x] then
        if log_only then
            if not quiet then ev_d("display_adopt_candidate", e, x, perk, nil, nil, now, true) end
            return
        end
        RW_n = cap_put(RW, RW_n, NODE_REWRITE_CAP, eid, { x = x, y = perk, t = now, adopted = true })
        ND.n.adopted = ND.n.adopted + 1
        if not quiet then ev_d("display_adopted", e, x, perk, nil, nil, now, false) end
    end
end

local function node_effect_pre(args)
    if ND.in_sim() then return end                              -- training sim: vanilla nodes, no display rewrite
    if K.containers.state == "armed" and (ND.state == "armed" or ND.state == "log_only") and _keys ~= nil
            and (_keys.node_n or 0) > 0 then
        local ok, err = pcall(node_spawn, args)
        if not ok then                                          -- fail safe: stop rewriting, keep the pickup rules
            ND.n.failed = ND.n.failed + 1
            ND.state, ND.blocker = "unverified", "hook_error"
            S.last_error = string.sub("node_display: " .. tostring(err), 1, MAX_ERROR_LEN)
        end
    end
    return S.call_original
end

-- {"schema":"pragmata.node_markers/1","pending_node_perk_ids":[uint32,...]} -> (set, n) or nil (rack_display format).
function M.parse_node_markers(text)
    if type(text) ~= "string" or #text > NODE_MARKER_MAX_READ then return nil end
    if string.match(text, '"schema"%s*:%s*"([^"]*)"') ~= NODE_MARKER_SCHEMA then return nil end
    local arr = string.match(text, '"pending_node_perk_ids"%s*:%s*(%b[])')
    if arr == nil then return nil end
    local set, n = {}, 0
    for tok in string.gmatch(string.sub(arr, 2, -2), "[^,%s]+") do
        local v = tonumber(tok)
        if v == nil or v ~= math.floor(v) or v < 0 or v > UINT32_MAX then return nil end
        if n >= NODE_MARKER_MAX_IDS then break end
        if not set[v] then set[v] = true; n = n + 1 end
    end
    return set, n
end

local function load_node_markers()
    local open = S.env.open or io.open
    local ok, f = pcall(open, NODE_MARKER_PATH, "r")
    if not ok or f == nil then ND.pending, ND.pending_n, ND.mk_state = {}, 0, "missing"; return end
    local rok, data = pcall(function() local d = f:read(NODE_MARKER_MAX_READ + 1); f:close(); return d end)
    local set, n = nil, 0
    if rok then set, n = M.parse_node_markers(data) end
    if set == nil then ND.pending, ND.pending_n, ND.mk_state = {}, 0, "bad"; return end
    ND.pending, ND.pending_n, ND.mk_state = set, n, "ok"
end

local function drawable(inst, vp)
    return not inst.taken and ND.pending[inst.x] == true and not vp[inst.x]
end

node_poll = function(now, file)
    -- pending file feeds reload adoption: needs only the spawn hook
    if file then
        if ND.state == "armed" or ND.markers == "armed" then load_node_markers() end
        return
    end
    if ND.markers ~= "armed" then return end                    -- camera sample is for drawing only
    -- This poll's marker view (plain data from the entry's note_snapshot); a fresh, settled view binds every
    -- not yet bound instance to its scene set (inst.bsim: spawned inside a sim -> never drawn)
    if ND.view_fn ~= nil then
        local vok, v = pcall(ND.view_fn)
        if vok and type(v) == "table" and v ~= ND.view then
            ND.view, ND.view_t = v, now
            if v.settled == true then
                for _, inst in pairs(NI) do
                    if not inst.bound then inst.scn, inst.bsim, inst.bound = v.scenes, v.sim == true, true end
                end
            end
        end
    end
    if ND.pending_n == 0 or _keys == nil then return end
    local vp = _keys.vanilla_perks or {}
    for _, inst in pairs(NI) do
        if drawable(inst, vp) then
            local gpc = S.sdk ~= nil and S.sdk.get_primary_camera or nil
            if type(gpc) ~= "function" then return end
            local ok, cam = pcall(gpc)
            if not ok or cam == nil then return end
            local pok, p = pcall(obj_pos, cam)
            if pok and p ~= nil then ND.cam, ND.cam_t = p, now end
            return
        end
    end
end

local NODE_R2 = NODE_MARKER_RANGE * NODE_MARKER_RANGE

-- May this instance draw under view v? No view (deps without marker_view) = yes. With the runner's catalog
-- scene id of the entry (key containers[].scene) and a known scene list: exactly while that scene is current. Otherwise
-- it must be bound outside a sim, and its bound scene set must meet the current one (either side unknown: distance
-- only).
local function node_view_ok(inst, v)
    if v == nil then return true end
    local cur = v.scenes
    if inst.escn ~= nil and cur ~= nil then return cur[inst.escn] == true end
    if not inst.bound or inst.bsim then return false end
    local b = inst.scn
    if cur == nil or b == nil then return true end
    for h in pairs(b) do
        if cur[h] then return true end
    end
    return false
end

local function node_frame_body()
    local now = clock()
    ND.drawn, ND.scene_hidden = 0, 0
    if ND.pending_n == 0 or _keys == nil then return end
    -- AP icons are hidden over sim node pickups, floating in the Shelter, and over the Stamp Club menu
    local mv = ND.view
    if mv ~= nil then
        local vt = ND.view_t
        if vt == nil or now < vt or now - vt > NODE_VIEW_MAX_AGE then ND.hidden = "stale"; return end
        if mv.sim == true then ND.hidden = "sim"; return end
        if mv.busy == true then ND.hidden = "busy"; return end
    end
    ND.hidden = nil
    local cam = ND.cam
    if cam == nil or ND.cam_t == nil or now < ND.cam_t or now - ND.cam_t > NODE_CAM_MAX_AGE then return end
    local drw, V3, icon = rawget(_G, "draw"), rawget(_G, "Vector3f"), ND.icon
    if icon == nil or type(drw) ~= "table" or type(drw.world_to_screen) ~= "function" or V3 == nil then return end
    local vp, n = _keys.vanilla_perks or {}, 0
    for _, inst in pairs(NI) do
        local p = inst.pos
        if drawable(inst, vp) then
            if not node_view_ok(inst, mv) then
                ND.scene_hidden = ND.scene_hidden + 1  -- another scene / spawned in a sim / not bound yet
            else
                local dx, dy, dz = p[1] - cam[1], p[2] - cam[2], p[3] - cam[3]
                if dx * dx + dy * dy + dz * dz <= NODE_R2 then
                    local v = inst.v3
                    if v == nil then
                        v = V3.new(p[1], p[2] + NODE_MARKER_LIFT, p[3])
                        inst.v3 = v
                    end
                    local s = drw.world_to_screen(v)
                    if s ~= nil then
                        icon(s.x - NODE_ICON_HALF, s.y - NODE_ICON_HALF)
                        n = n + 1
                    end
                end
            end
        end
    end
    ND.drawn = n
end

-- re.on_frame (registered by install when markers are armed): drawing only.
function M.frame()
    if ND.markers ~= "armed" or K.containers.state ~= "armed" then return end
    if not pcall(node_frame_body) then ND.frame_errors = ND.frame_errors + 1 end
end

local function install_node_display(sdk_)
    local mode = S.node_display
    if mode == "off" or not K.containers.on then ND.state, ND.blocker = "off", nil; return end
    if K.containers.state ~= "armed" then ND.state, ND.blocker = "unverified", "containers_not_armed"; return end
    local md, why = resolve(sdk_, SPECS.node_effect)
    if md == nil then ND.state, ND.blocker = "unverified", "start_drop_item_effect_" .. tostring(why); return end
    local pm = {}
    for i, p in ipairs(POS_SPECS) do
        pm[i] = tmethod(td_of(sdk_, { p[1] }), p[2], p[3], 0)
        if pm[i] == nil then ND.state, ND.blocker = "unverified", "position_" .. p[3]; return end
    end
    ND.pos_md = pm
    if field_td(sdk_, "app.DropItemContainerObject", "_ContainerHandle", "^app%.structure%.ItemContainerData$") == nil
        then
        ND.state, ND.blocker = "unverified", "field_ContainerHandle"; return
    end
    local item_td = field_td(sdk_, "app.structure.ItemContainerData", "_Item", "ItemContainerData[%./%+]ItemInfo$")
    if item_td == nil then ND.state, ND.blocker = "unverified", "field_Item"; return end
    if tfield(item_td, "_PerkID", "^System%.UInt32$") == nil or tfield(item_td, "_ItemID", "^System%.UInt32$") == nil
        then
        ND.state, ND.blocker = "unverified", "item_info_fields"; return
    end
    local state, blocker = mode, nil
    if mode == "armed" then                                     -- never write without a verified cache clear
        ND.set_acq = tmethod(item_td, "set_AcquisitionItemInfo(app.AcquisitionItemInfo)", "set_AcquisitionItemInfo", 1,
                             "^app%.AcquisitionItemInfo$")
        ND.get_acq = tmethod(item_td, "get_AcquisitionItemInfo()", "get_AcquisitionItemInfo", 0)
        if ND.set_acq == nil or ND.get_acq == nil then state, blocker = "log_only", "item_info_cache_unverified" end
    end
    -- optional piece: the prompt holder patch (unverified -> no patch; the display rewrite itself still runs)
    local htd = field_td(sdk_, "app.DropItemContainerObject", "_WeaponInspectArea",
        "^app%.WeaponInspectAreaTriggerHolder$")
    if htd ~= nil and tfield(htd, "_SkillID", "^System%.UInt32$") ~= nil then
        ND.holder = "armed"
        ND.holder_acq = tfield(htd, "_IsAcquired", "^System%.Boolean$") ~= nil
    else
        ND.holder = "unverified"
    end
    if not hook(md, node_effect_pre) then ND.state, ND.blocker = "unverified", "hook_failed"; return end
    ND.state, ND.blocker = state, blocker
    if S.node_markers then
        local ok, ov = pcall(require, "pragmata_ap.ap_notify_overlay")   -- the rack marker icon (no side effect)
        if ok and type(ov) == "table" and type(ov.draw_icon) == "function" then ND.icon = ov.draw_icon end
        -- the frame callback itself was registered by M.configure (script load, never inside a frame callback)
        ND.markers = (ND.icon ~= nil and S.frame_registered) and "armed" or "unverified"
    end
end

-- ---------------------------------------------------------------------------
-- Install (one-shot, from the entry's world-loaded poll after the host observers installed)
-- ---------------------------------------------------------------------------
-- containers: acquireItems PRE (acquisition observer hook) resolves the key by spawn id, drop context id or position;
-- pickDropItem PRE (weapon pickup observer hook, after the rack logic) then skips once per window. Needs both hosts.
local function install_containers(hosts)
    local k = K.containers
    if not k.on then return end
    if hosts.container_acquire ~= true then k.state, k.blocker = "unverified",
        "acquisition_observer_hook_unarmed"; return end
    if hosts.pick_drop_item ~= true then k.state, k.blocker = "unverified",
        "weapon_pickup_observer_hook_unarmed"; return end
    k.state, k.blocker = "armed", nil
    -- Box-drop attribution read path (M.box_pre): via.GameObject.getComponent(System.Type) + the System.Types of
    -- the drop container classes and app.ItemCore. Any gap -> 'unverified': no mark, boxes stay vanilla.
    local bx, sdk_ = S.bx, S.sdk
    local bok = pcall(function()
        bx.gc = tmethod(td_of(sdk_, { "via.GameObject" }), "getComponent(System.Type)", "getComponent", 1,
                        "^System%.Type$")
        if type(sdk_.typeof) ~= "function" then return end
        for i, n in ipairs(bx.types) do bx.sys[i] = sdk_.typeof(n) end
        bx.core_sys = sdk_.typeof("app.ItemCore")
    end)
    local nsys = 0
    for i = 1, #bx.types do if bx.sys[i] ~= nil then nsys = nsys + 1 end end
    if not bok then bx.state, bx.blocker = "unverified", "install_error"
    elseif bx.gc == nil then bx.state, bx.blocker = "unverified", "get_component_unresolved"
    elseif nsys == 0 then bx.state, bx.blocker = "unverified", "typeof_unavailable"
    else bx.state, bx.blocker = "armed", nil end
end

-- deps = { sdk, hosts = { container_acquire, pick_drop_item, popup_enabled, popup_inventory } (booleans),
--          in_sim = fn | nil (sim-vanilla node rules), marker_view = fn | nil (node marker scope, per poll) }.
function M.try_install(deps)
    if not any_on() or S.attempted then return M.status() end
    S.attempted = true
    local ok, err = pcall(function()
        local sdk_ = deps and deps.sdk
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_managed_object) ~= "function"
                or type(sdk_.to_int64) ~= "function" or type(sdk_.find_type_definition) ~= "function"
                or type(sdk_.PreHookResult) ~= "table" then
            for _, kind in ipairs(KINDS) do
                if K[kind].on then K[kind].state, K[kind].blocker = "unverified", "sdk_unavailable" end
            end
            return
        end
        S.sdk = sdk_
        S.call_original = sdk_.PreHookResult.CALL_ORIGINAL
        S.skip_original = sdk_.PreHookResult.SKIP_ORIGINAL
        local hosts = type(deps.hosts) == "table" and deps.hosts or {}
        if type(deps.in_sim) == "function" then ND.sim_fn = deps.in_sim end
        if type(deps.marker_view) == "function" then ND.view_fn = deps.marker_view end  -- node marker scope
        install_containers(hosts)
        if not pcall(install_node_display, sdk_) then ND.state, ND.blocker = "unverified", "install_error" end
        install_props(sdk_)
        if not pcall(S.xp.install, sdk_) then S.xp.state, S.xp.blocker = "unverified", "install_error" end
        install_sims(sdk_)
        install_rem(sdk_, hosts)
    end)
    if not ok then
        S.last_error = string.sub(tostring(err), 1, MAX_ERROR_LEN)
        for _, kind in ipairs(KINDS) do
            local k = K[kind]
            if k.on and k.blocker == "pending_install" then k.state, k.blocker = "unverified", "install_error" end
        end
    end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block()
    local events = {}
    for i = 1, _count do events[i] = _ring[i] end
    local state, blocker = { __order = KINDS }, { __order = KINDS }
    for _, k in ipairs(KINDS) do state[k], blocker[k] = K[k].state, K[k].blocker end
    local loaded = { __order = LOADED }
    for _, n in ipairs(LOADED) do loaded[n] = _keys ~= nil and _keys.n[n] or 0 end
    local counters = { __order = COUNTERS }
    for _, n in ipairs(COUNTERS) do counters[n] = C[n] end
    local live = 0
    for _, inst in pairs(NI) do if not inst.taken then live = live + 1 end end
    local vst = "none"  -- marker view: none | ok | stale
    if ND.view ~= nil and ND.view_t ~= nil then
        local now = clock()
        vst = (now >= ND.view_t and now - ND.view_t <= NODE_VIEW_MAX_AGE) and "ok" or "stale"
    end
    local nd = { mode = S.node_display, state = ND.state, blocker = ND.blocker, holder = ND.holder,
        markers = ND.markers,
                 marker_file = ND.mk_state, pending = ND.pending_n, drawn = ND.drawn, frame_errors = ND.frame_errors,
                 view = vst, hidden = ND.hidden, scene_hidden = ND.scene_hidden,
                 instances = live, rewrites = RW_n, __order = ND_ORDER }
    for k, v in pairs(ND.n) do nd[k] = v end
    return { schema = SCHEMA, state = state, blocker = blocker, keys_loaded = loaded, keys_error = _keys_error,
             counters = counters, events = events, node_replace = S.node_replace, node_display = nd,
             expander = S.xp.block(), __order = BLOCK_ORDER,
             box_link = { state = S.bx.state, blocker = S.bx.blocker, marks = S.bx.n,
                          __order = { "state", "blocker", "marks" } } }
end

function M.status()
    local st = { attempted = S.attempted, last_error = S.last_error, keys_error = _keys_error,
                 node_display = ND.state, node_display_blocker = ND.blocker, node_markers = ND.markers,
                 expander = S.xp.state, expander_blocker = S.xp.blocker, box_link = S.bx.state,
                 box_link_blocker = S.bx.blocker }
    for _, k in ipairs(KINDS) do st[k], st[k .. "_blocker"] = K[k].state, K[k].blocker end
    return st
end

M._internals = {
    SCHEMA = SCHEMA, KEYS_PATH = KEYS_PATH, RING_CAP = RING_CAP, WINDOW_MAX = WINDOW_MAX, POS_TOL = POS_TOL,
    BOX_MARK_CAP = BOX_MARK_CAP,
    CABIN_COIN = CABIN_COIN, REM_CANDIDATES = REM_CANDIDATES, SPECS = SPECS, GATE_KEY = GATE_KEY,
    STORY_ITEM_IDS = STORY_ITEM_IDS, STORY_PERK_IDS = STORY_PERK_IDS, KEY_ITEM_IDS = KEY_ITEM_IDS,
    PROP_ARMABLE_IDS = PROP_ARMABLE_IDS,
    NODE_PERK_IDS = NODE_PERK_IDS, NODE_FAMILY = NODE_FAMILY, NODE_REPLACE_MODE = NODE_REPLACE_MODE,
    NODE_DISPLAY_MODE = NODE_DISPLAY_MODE, NODE_MARKERS = NODE_MARKERS, NODE_MARKER_PATH = NODE_MARKER_PATH,
    PIN_NODE_DROP_EFFECT = PIN_NODE_DROP_EFFECT, NODE_MARKER_LIFT = NODE_MARKER_LIFT,
    NODE_VIEW_MAX_AGE = NODE_VIEW_MAX_AGE,
    env = function(e) S.env = type(e) == "table" and e or {} end,
    windows = function() return W end,
    rewrites = function() return RW end,
    instances = function() return NI end,
    node_icon = function(f) ND.icon = f end,
}

return M
