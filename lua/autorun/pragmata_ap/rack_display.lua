-- pragmata_ap.rack_display: off-by-default weapon-rack "as owned" display (flag RACK_DISPLAY_AS_OWNED_ENABLED in
-- pragmata_ap.lua; needs the weapon pickup, rack suppress and rack replace flags). A rack of a weapon W the player
-- does not own is shown as a vanilla rack of an owned weapon O of W's category; an owned W stays vanilla; with no
-- owned weapon in the category the rack is unchanged (the pickup is suppressed and the runner sends a placeholder).
-- Required by weapon_pickup_observer.configure_rack_display and the entry's marker overlay. Reads the observer's
-- ownership and marker view and pragmata_ap/rack_markers.json. Writes only the rack instance's own display fields.
-- Safety: every state write runs inside the game-called isInteractable PRE; every native piece is verified at install
-- and an unverified piece disables only itself; bodies run under pcall; per-instance work is bounded.

local reflect = require("pragmata_ap.reflect")

local M = {}

local RACK_TYPE    = "app.sm90_112PropDriver"
local HOLDER_TYPE  = "app.WeaponInspectAreaTriggerHolder"
local EFFECT_TYPE  = "app.WeaponResidentEffectController"
local TRIGGER_TYPE = "app.WeaponInspectAreaTrigger"
local CORE_TYPE    = "app.PropCore"
local MESH_TYPE    = "via.render.Mesh"
local MESH_HOLDER  = "via.render.MeshResourceHolder"
local MAT_HOLDER   = "via.render.MeshMaterialResourceHolder"
local MESH_RES     = "via.render.MeshResource"
local MAT_RES      = "via.render.MeshMaterialResource"
local VIEW_FIELD   = "<IsViewItemInfo>k__BackingField"
local UI_TYPE      = "app.gui.ui3010"
local ACQ_TYPE     = "app.AcquisitionItemInfo"
local WI_TYPE      = "app.WeaponItemInfo"
local QTY_TYPE     = "app.ItemQuantityInfo"
local UI_PARAMS    = { ACQ_TYPE, "System.Guid", "app.GuiPostureData", "System.Single", "System.Boolean",
                       "System.Boolean", "System.Boolean", "System.Boolean", "System.Boolean", "app.TextMessageData",
                       "System.Boolean", "System.Boolean" }
local UNIT_PAT     = "^app%.WeaponResidentEffectController[%./%+]Type$"
local UINT32_MAX   = 4294967295
local INT32_MIN, TWO32 = -2147483648, 4294967296
local GUID_PATTERN = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"
local ZERO_GUID    = "00000000-0000-0000-0000-000000000000"

local EVAL_PERIOD    = 1.0     -- s between evaluations of one instance (ownership / slot / ammo re-check)
local INSPECT_PERIOD = 0.2     -- s between inspect-flag reads of one not yet inspected instance
local OWN_TTL        = 30.0    -- s ownership cache (a full state-unit scan); invalidated by inventory hooks
local SLOT_TTL       = 0.5     -- s hasGadgetFromID cache
local CAM_PERIOD     = 0.25    -- s between camera position samples (in the hook, only with pending markers)
local CAM_MAX_AGE    = 2.0     -- s: an older camera sample draws nothing
local MARKER_PERIOD  = 1.0     -- s between marker-file reads (<= 1 Hz)
local MARKER_RANGE   = 25.0    -- m from the camera
local VIEW_MAX_AGE   = 3.0     -- s: a marker view older than this (the entry polls at 2 Hz) -> no markers
local INSPECT_RANGE  = 8.0     -- m camera -> rack root for an inspect flag to count (guards spawn-time flags)
local MARKER_LIFT    = 0.45    -- m above the float-icon anchor (keeps the game's own float icon visible)
local INSTANCE_CAP   = 64
local INSTANCE_TTL   = 120.0   -- s since last seen; older instances are not drawn
local MAX_APPLIES    = 4       -- per instance per boot (as-owned rewrites incl. re-applies)
local MESH_NODES     = 8       -- transform nodes walked below the rack root (depth <= 2)
local RES_CAP        = 64      -- created resource holders (one per path, never released)
local LOG_CAP        = 96
local INSPECT_RATE   = 4       -- rack_inspect events per second (take fallback exempt)
local MARKER_MAX_READ = 8192
local MARKER_MAX_IDS  = 64
local MARKER_PATH    = "pragmata_ap/rack_markers.json"
local MARKER_SCHEMA  = "pragmata.rack_markers/1"
local ICON_HALF      = 13
local MR_PERIOD      = 0.25    -- s between get_MeshReady polls of one swapped instance
local MR_TIMEOUT     = 10.0    -- s after a swap: still not ready -> log mesh_not_ready, stop polling
local MR_MAX_REFRESH = 2       -- refresh attempts per swap (read-back failures retried up to this)
local PROBE_MAX      = 4       -- swapped instances per boot that log mesh_ready_probe lines
local PRELOAD_RECHECK = 2.0    -- s between get_Ready re-checks of a timed-out preload (the game may load O later)
local PRELOAD_TIMEOUT = 15.0   -- s after a rack-prefab preload started: still not Ready -> preload_timeout
local PM_PERIOD      = 0.25    -- s between preload-ready polls of one instance whose mesh swap is deferred
local ME_DELAY       = 1.0     -- s after a swap with meshes still not ready: one Mesh disable/enable toggle
local PF_TRY_MAX     = 16      -- bounded preload_try entries per boot
local PRELOAD_CYCLES = 8        -- addRef -> Ready -> swap -> release cycles per owned weapon per boot
local PM_TYPE, PC_TYPE = "app.PropManager", "app.PrefabController"
-- gadget weapon id (the rack's Configure weapon id) -> { kind_hash, "NN" of the rack prefab sm90_112_NN }
local PRELOAD = {
    [163051433]  = { 2562747542, "01" }, [860467045]  = { 3881143940, "02" }, [1028629837] = { 1494543748, "03" },
    [713657173]  = { 984259523,  "04" }, [2427932221] = { 3163974854, "05" }, [494541585]  = { 1208641251, "06" },
    [3613536690] = { 3694736594, "07" }, [2620883957] = { 3332412458, "08" }, [2600790876] = { 2588310054, "09" },
    [1504483110] = { 277005062,  "13" }, [3183340999] = { 870820734,  "14" }, [2629333698] = { 146101154,  "15" },
    [1107688515] = { 2165860718, "16" }, [4281100518] = { 1572683949, "17" }, [3320209826] = { 2889702283, "18" },
}
local GUID_MIN_PTR   = 65536   -- a Guid arg pointer below this is not a pointer
local GUID_MAX_PTR   = 0x7FFFFFFEFFFF   -- Windows x64 user-mode limit: above (or negative) = not a pointer
local FLAG_MAX_AGE   = 0.6     -- s: a panel rewrite needs the instance's inspect/view flag read true this recently
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"   -- set by the session grant runner around its calls

-- ---------------------------------------------------------------------------
-- Category table: enum app.WeaponResidentEffectController.Type = None 0, Attack 1, Tactics 2,
-- Defense 3. Membership follows the game's own text (GUIReinforceUserData _UnlockDescription
-- "An Attack Unit ..." / "A Tactical Unit ..." / "A Defense Unit ..."); e.g. the Stasis Net
-- rack has _UnitType 2. Absent = no category (suppression path): primaries (Grip Gun
-- 775612873, Pulse Carbine 1028629837) and the DLC weapon 3516715133, so a primary is never a
-- candidate.
-- ---------------------------------------------------------------------------
local ATTACK, TACTICS, DEFENSE = 1, 2, 3
local ORDER = {   -- fixed candidate order (deterministic "any unlocked" pick)
    163051433,  860467045, 3613536690, 3320209826, 494541585, 1107688515,   -- Attack
    2427932221, 2620883957, 2600790876, 3183340999, 4281100518,             -- Tactics
    1504483110, 2629333698, 713657173,                                      -- Defense
}
local CATEGORY = {
    [163051433]  = ATTACK,    -- Shockwave Gun
    [860467045]  = ATTACK,    -- Charge Piercer
    [3613536690] = ATTACK,    -- Photon Laser
    [3320209826] = ATTACK,    -- Homing Missiles
    [494541585]  = ATTACK,    -- Jackhammer
    [1107688515] = ATTACK,    -- Lim Cannon
    [2427932221] = TACTICS,   -- Stasis Net
    [2620883957] = TACTICS,   -- Riot Blaster
    [2600790876] = TACTICS,   -- Sticky Bombs
    [3183340999] = TACTICS,   -- Code Generator
    [4281100518] = TACTICS,   -- Hacking Mines
    [1504483110] = DEFENSE,   -- Decoy Generator
    [2629333698] = DEFENSE,   -- Impact Barrier
    [713657173]  = DEFENSE,   -- Drone Hive
}
-- Canonical resource paths of O's own rack prefab sm90_112_NN, in the exact case the game
-- spells them (the RSZ strings of the rack prefabs). { dir, file stem, outline spelling }:
-- body mesh dir..stem..".mesh" / dir..stem.."_Mat.mdf2"; outline dir..stem.."_<sp>.mesh" /
-- "_<sp>_Mat.mdf2" (the spelling differs per weapon: Outline / OutLine; nil = no outline
-- mesh, Lim Cannon). A wrong-case path is a different (never loaded) runtime resource, so
-- these strings are never derived from W's paths.
local O_PATHS = {
    [163051433] = { "Item/Model/It03100/wp1300/00/", "wp1300_00", "Outline" },    -- Shockwave Gun
    [860467045] = { "Item/Model/It01400/wp1400/00/", "wp1400_00", "OutLine" },    -- Charge Piercer
    [3613536690] = { "Item/Model/It01700/wp1700/00/", "wp1700_00", "Outline" },   -- Photon Laser
    [3320209826] = { "Item/Model/It02600/wp2600/00/", "wp2600_00", "Outline" },   -- Homing Missiles
    [494541585] = { "Item/Model/It01600/wp1600/00/", "wp1600_00", "Outline" },    -- Jackhammer
    [1107688515] = { "Item/Model/It02700/wp2800/00/", "wp2800_00", nil },         -- Lim Cannon (body only)
    [2427932221] = { "Item/Model/It01300/wp1510/00/", "wp1510_00", "OutLine" },   -- Stasis Net
    [2620883957] = { "Item/Model/It01800/wp1800/00/", "wp1800_00", "Outline" },   -- Riot Blaster
    [2600790876] = { "Item/Model/It01900/wp1900/00/", "wp1900_00", "Outline" },   -- Sticky Bombs
    [3183340999] = { "Item/Model/It02200/wp2200/00/", "wp2200_00", "Outline" },   -- Code Generator
    [4281100518] = { "Item/Model/It02500/wp2700/00/", "wp2700_00", "Outline" },   -- Hacking Mines
    [1504483110] = { "Item/Model/It02100/wp2100/00/", "wp2100_00", "Outline" },   -- Decoy Generator
    [2629333698] = { "Item/Model/It02300/wp2300/00/", "wp2300_00", "Outline" },   -- Impact Barrier
    [713657173] = { "Item/Model/It01200/wp1100/00/", "wp1100_00", "Outline" },    -- Drone Hive
}
-- Per-weapon display offset (metres, local position added to each rack mesh node while O's
-- model is shown; vanilla racks are authored for W's model, so a taller/longer O can clip
-- into the floor). Default (absent) = zero. The Jackhammer value is an estimate. Never
-- touches the interaction trigger.
local DISPLAY_OFFSET = {
    [494541585] = { y = 0.15 },    -- Jackhammer
}
function M.display_offset(o)
    local e = DISPLAY_OFFSET[o]
    if e == nil then return 0, 0, 0 end
    return e.x or 0, e.y or 0, e.z or 0
end

-- Bind timing / re-bind cycles (see mesh_bind_step / rebind_step).
local BIND_DELAY = 3.0   -- s from the first holder creation of O to the first bind (Mesh readiness)
local RB = { at = { 2.0, 5.0, 15.0, 5.0 },  -- s after the previous bind: cycle 1, 2, 3, then the give-up check
             gap = 0.5,                      -- s W's holders stay bound before O's are set again
             probe_max = 12 }                -- mesh_ready_probe 'rebind n' lines per boot

-- ---------------------------------------------------------------------------
-- Pure helpers (no SDK)
-- ---------------------------------------------------------------------------
function M.category(w) return CATEGORY[w] end

-- Same-category weapon ids except `w`, in ORDER ({} for no category).
function M.category_ids(w)
    local out, cat = {}, CATEGORY[w]
    if cat == nil then return out end
    for _, c in ipairs(ORDER) do
        if c ~= w and CATEGORY[c] == cat then out[#out + 1] = c end
    end
    return out
end

-- Never an O: Lim Cannon fires the player's Lunafilament (no own ammo) and the game has no
-- Lim Cannon rack, so a rack 'refill' as Lim Cannon is meaningless (and its missing outline
-- mesh left W's outline visible).
local NEVER_O = { [1107688515] = true }
M.NEVER_O = NEVER_O

-- O for a rack of unowned W: owned[c] == true (observer DR.own read) in W's category, with a
-- display model (O_PATHS). With a numeric `seed`: one of all those unlocked weapons, picked
-- by seed (stable per rack instance; changes only when the unlocked set changes) ->
-- (O, "random"). Without a seed: slotted(c) == true first ("equipped"), else the first
-- unlocked in ORDER ("unlocked"). Returns (O, how) or (nil, reason).
function M.choose(w, owned, slotted, seed)
    local cat = CATEGORY[w]
    if cat == nil then return nil, "no_category" end
    if type(owned) ~= "table" then return nil, "ownership_unknown" end
    local first, list = nil, {}
    for _, c in ipairs(ORDER) do
        if c ~= w and CATEGORY[c] == cat and owned[c] == true and not NEVER_O[c] and O_PATHS[c] ~= nil then
            if type(seed) == "number" then
                list[#list + 1] = c
            else
                if slotted ~= nil and slotted(c) == true then return c, "equipped" end
                if first == nil then first = c end
            end
        end
    end
    if #list > 0 then return list[math.floor(seed) % #list + 1], "random" end
    if first ~= nil then return first, "unlocked" end
    return nil, "no_unlocked_in_category"
end

-- Stable per-rack seed (ContextID, else root position, else instance key); nil-safe.
function M.seed_for(ctx, pos, key)
    local s
    if type(ctx) == "string" then s = ctx
    elseif type(pos) == "table" and type(pos.x) == "number" and type(pos.y) == "number" and type(pos.z) == "number" then
        s = string.format("%.1f/%.1f/%.1f", pos.x, pos.y, pos.z)
    else s = tostring(key) end
    local h = 5381
    for i = 1, #s do h = (h * 33 + string.byte(s, i)) % 4294967296 end
    return h
end

-- O's canonical { mesh path, mdf2 path } for a rack mesh role ("body" | "outline"); nil = O has none (or unknown O).
function M.o_paths(o, role)
    local e = O_PATHS[o]
    if e == nil then return nil end
    if role == "outline" then
        if e[3] == nil then return nil end
        return e[1] .. e[2] .. "_" .. e[3] .. ".mesh", e[1] .. e[2] .. "_" .. e[3] .. "_Mat.mdf2"
    end
    return e[1] .. e[2] .. ".mesh", e[1] .. e[2] .. "_Mat.mdf2"
end

-- {"schema":"pragmata.rack_markers/1","pending_weapon_ids":[uint32,...]} -> (set, n) or nil.
function M.parse_markers(text)
    if type(text) ~= "string" or #text > MARKER_MAX_READ then return nil end
    local sch = string.match(text, '"schema"%s*:%s*"([^"]*)"')
    if sch ~= MARKER_SCHEMA then return nil end
    local arr = string.match(text, '"pending_weapon_ids"%s*:%s*(%b[])')
    if arr == nil then return nil end
    local set, n = {}, 0
    for tok in string.gmatch(string.sub(arr, 2, -2), "[^,%s]+") do
        local v = tonumber(tok)
        if v == nil or v ~= math.floor(v) or v < 0 or v > UINT32_MAX then return nil end
        if n >= MARKER_MAX_IDS then break end
        if not set[v] then set[v] = true; n = n + 1 end
    end
    return set, n
end

-- ---------------------------------------------------------------------------
-- State
-- ---------------------------------------------------------------------------
local function fresh()
    return {
        state = "off", blocker = nil, faulted = false, last_error = nil,
        hook = "off", fields = "off", mesh = "off", block = "off", inspect = "off", view = false, unit = false,
        ctx_ok = false, mesh_blocker = nil, field_blocker = nil,
        opts = { mesh_swap = true, block_full = true, panel = true, effect_refresh = true, preload = true,
                 holder_acquired = true, mesh_reenable = false, rebind = true, bind_delay = BIND_DELAY },
        t_created = {}, rb_n = 0, rb_ok = 0, rb_giveup = 0, rb_probe = 0,
        preload = "off", preload_blocker = nil, pl = {},
        pl_n = { started = 0, ready = 0, timeout = 0, failed = 0, released = 0 },
        pf_tries = {},
        holder_acq = "off", holder_acq_blocker = nil, ha_ok = 0, ha_fail = 0,
        me = "off", me_blocker = nil, me_ok = 0, me_fail = 0,
        deferred = 0,
        refresh = "off", refresh_blocker = nil, rf_ok = 0, rf_fail = 0, mp_ok = false, mp_n = 0,
        panel = "off", panel_blocker = nil, qty_ok = false, shown_w = {}, panel_n = 0, panel_skip = 0,
        link = "none", link_logged = nil, guid_logged = false, guid_raw = nil, g_match = 0, g_nomatch = 0,
        g_fallback = 0,
        mr_ok = false, mr_blocker = nil, mr_pending = 0, mr_refresh = 0, mr_timeout = 0, mr_fail = 0,
        inst = {}, n = 0, insp_ctx = {}, insp_ts = {}, insp_i = 1,
        log = {}, log_n = 0, log_dropped = 0, emitted = 0,
        own = nil, own_t = nil, slot = {}, slot_t = nil,
        cam = nil, cam_t = nil, cam_ok_t = nil,
        pending = {}, pending_n = 0, mk_t = nil, mk_state = "none", drawn = 0, frame_errors = 0,
        mview = nil, mview_t = nil, mk_hidden = nil, scene_hidden = 0,      -- marker view (S.view = view flag)
        res = {}, res_n = 0, any_block = 0, false_ptr = nil, insp_far = 0,
    }
end
local S = fresh()
local D = nil        -- deps from weapon_pickup_observer (install)
local MD = {}        -- verified method definitions
local T = {}         -- System.Type handles
local _env = { open = nil }
local _icon = nil
local _overlay = false

-- Test seam / reset (mock suites only; never called by the shipped entry).
function M.configure(e) if type(e) == "table" then _env.open = e.open or _env.open end end
function M._state() return S end
function M._reset() S, D, MD, T = fresh(), nil, {}, {} end

local function fname(td)
    if td == nil then return nil end
    local ok, n = pcall(function() return td:get_full_name() end)
    if ok and type(n) == "string" then return n end
    return nil
end

local function rtype(obj)
    if obj == nil then return nil end
    local ok, td = pcall(function() return obj:get_type_definition() end)
    if not ok then return nil end
    return fname(td)
end

local field = reflect.field

local function u32(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    if v >= 0 and v <= UINT32_MAX then return v end
    if v >= INT32_MIN and v < 0 then return v + TWO32 end
    return nil
end

local function bool(v)
    if type(v) == "boolean" then return v end
    return nil
end

local function finite(v)
    return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

local function clock()
    local f = (D and D.clock) or os.clock
    local ok, t = pcall(f)
    if ok and type(t) == "number" and t == t then return t end
    return 0
end

local function short(err)
    local ok, s = pcall(function() return string.sub((string.gsub(tostring(err), "[%c\127]", " ")), 1, 120) end)
    return ok and s or "error"
end

local function fault(where, err)
    S.faulted = true
    S.state = "faulted"
    S.blocker = where
    S.last_error = short(where .. (err ~= nil and (": " .. tostring(err)) or ""))
end

local LOG_ORDER = { "action", "weapon_id", "shown_as", "reason", "mesh", "context_id", "game_timestamp" }
local function log(action, inst, reason, now)
    local e = { action = action, weapon_id = inst and inst.w or nil, shown_as = inst and inst.shown or nil,
                reason = reason, mesh = inst and inst.mesh or nil, context_id = inst and inst.ctx or nil,
                game_timestamp = math.floor((now or 0) * 1000), __order = LOG_ORDER }
    if S.log_n < LOG_CAP then
        S.log_n = S.log_n + 1
        S.log[S.log_n] = e
    else
        for i = 2, S.log_n do S.log[i - 1] = S.log[i] end
        S.log[S.log_n] = e
        S.log_dropped = S.log_dropped + 1
    end
end

-- ---------------------------------------------------------------------------
-- Install (one-shot; called by weapon_pickup_observer.try_install after its build pin + replacement checks)
-- ---------------------------------------------------------------------------
local function resolve(sdk_, tn, sig, name)
    local ok, td = pcall(sdk_.find_type_definition, tn)
    if not ok or td == nil then return nil end
    local md = nil
    if sig ~= nil then
        local o, m = pcall(function() return td:get_method(sig) end)
        if o then md = m end
    end
    if md == nil and name ~= nil then
        local o, m = pcall(function() return td:get_method(name) end)
        if o then md = m end
    end
    return md
end

-- Exact static-ness, ordered param type names, return type (when given) and declaring type (when given).
local function verify(md, params, ret, decl, static)
    if md == nil then return false end
    local ok, good = pcall(function()
        if md:is_static() ~= (static == true) then return false end
        if md:get_num_params() ~= #params then return false end
        local pts = md:get_param_types()
        for i, p in ipairs(params) do
            if fname(pts and pts[i]) ~= p then return false end
        end
        if ret ~= nil and fname(md:get_return_type()) ~= ret then return false end
        if decl ~= nil and fname(md:get_declaring_type()) ~= decl then return false end
        return true
    end)
    return ok and good == true
end

-- Non-static instance field of exact type (string) or matching a pattern ({ pattern }); the owner must be a
-- reference type unless value_owner is true.
local function verify_field(sdk_, tn, fn, ftype, value_owner)
    local ok, good = pcall(function()
        local td = sdk_.find_type_definition(tn)
        if td == nil then return false end
        if not value_owner and td:is_value_type() ~= false then return false end
        local f = td:get_field(fn)
        if f == nil or f:is_static() ~= false then return false end
        local n = fname(f:get_type())
        if type(ftype) == "table" then return n ~= nil and string.find(n, ftype[1]) ~= nil end
        return n == ftype
    end)
    return ok and good == true
end

local function typeof(sdk_, tn)
    if type(sdk_.typeof) ~= "function" then return nil end
    local ok, t = pcall(sdk_.typeof, tn)
    if ok then return t end
    return nil
end

-- Verified before the rack-prefab preload is armed (key, declaring type, signature, name, params, return, decl).
local PC_SPECS = {
    { "pc_catalog", PM_TYPE, "getCatalogItem(System.UInt32)", "getCatalogItem", { "System.UInt32" }, PC_TYPE, PM_TYPE },
    { "pc_addref",  PC_TYPE, "addRef()",          "addRef",          {}, "System.Void",    PC_TYPE },
    { "pc_release", PC_TYPE, "release()",         "release",         {}, "System.Void",    PC_TYPE },
    { "pc_ready",   PC_TYPE, "get_Ready()",       "get_Ready",       {}, "System.Boolean", PC_TYPE },
    { "pc_path",    PC_TYPE, "get_ResourcePath()", "get_ResourcePath", {}, "System.String", PC_TYPE },
    { "pc_destroy", PC_TYPE, "get_isDestroy()",   "get_isDestroy",   {}, "System.Boolean", PC_TYPE },
}

local MESH_SPECS = {
    { "get_mesh",  MESH_TYPE, "getMesh()", "getMesh", {}, MESH_HOLDER, MESH_TYPE },
    { "set_mesh",  MESH_TYPE, "setMesh(" .. MESH_HOLDER .. ")", "setMesh", { MESH_HOLDER }, "System.Void", MESH_TYPE },
    { "get_mat",   MESH_TYPE, "get_Material()", "get_Material", {}, MAT_HOLDER, MESH_TYPE },
    { "set_mat",   MESH_TYPE, "set_Material(" .. MAT_HOLDER .. ")", "set_Material", { MAT_HOLDER }, "System.Void",
      MESH_TYPE },
    { "child",     "via.Transform", "get_Child()", "get_Child", {}, "via.Transform", "via.Transform" },
    { "next",      "via.Transform", "get_Next()", "get_Next", {}, "via.Transform", "via.Transform" },
    { "mesh_path", MESH_HOLDER, "get_ResourcePath()", "get_ResourcePath", {}, "System.String", nil },
    { "mat_path",  MAT_HOLDER, "get_ResourcePath()", "get_ResourcePath", {}, "System.String", nil },
}

local function storage()
    local th = D and D.thread
    if th == nil then return nil end
    local ok, st = pcall(th.get_hook_storage)
    if ok and type(st) == "table" then return st end
    return nil
end

local on_pre   -- forward declarations (hook bodies)
local panel_pre

local function make_pre()
    return function(args)
        if S.state == "armed" and not S.faulted then
            local ok, err = pcall(on_pre, args)
            if not ok then fault("pre_error", err) end
        end
        return D.call_original
    end
end

-- The blocked result for this invocation (PRE stashed rd_block in the per-invocation storage), else nil.
-- One pre-built function: the POST calls it under pcall without allocating a closure per call.
local function post_block()
    local st = storage()
    if st ~= nil and st.rd_block then
        st.rd_block = nil
        return S.false_ptr
    end
    return nil
end

-- POST: retval unchanged, except false for an instance the PRE of this invocation marked blocked.
local function make_post()
    return function(retval)
        if S.any_block > 0 and S.state == "armed" and not S.faulted then
            local ok, v = pcall(post_block)
            if ok and v ~= nil then return v end
        end
        return retval
    end
end

-- Weapon Data panel (it is not driven by the rewritten Holder/Effect): PRE of
-- app.gui.ui3010.setItemInfo rewrites the panel's AcquisitionItemInfo from W to the O the
-- focused as-owned rack shows.
local function make_panel_pre()
    return function(args)
        if S.panel == "armed" and S.state == "armed" and not S.faulted and next(S.shown_w) ~= nil then
            local ok, err = pcall(panel_pre, args)
            if not ok then fault("panel_error", err) end
        end
        return D.call_original
    end
end

local function panel_post(retval) return retval end

local function install_panel(sdk_, deps)
    if not S.opts.panel then S.panel = "off"; return end
    local function no(why) S.panel, S.panel_blocker = "unverified", why end
    if S.fields ~= "armed" then return no("fields_unverified") end
    if type(deps.bullets) ~= "function" then return no("bullets") end
    local md = resolve(sdk_, UI_TYPE, "setItemInfo(" .. table.concat(UI_PARAMS, ", ") .. ")", "setItemInfo")
    if not verify(md, UI_PARAMS, "System.Void", UI_TYPE, false) then return no("set_item_info") end
    local vok, vt = pcall(function() return md:get_param_types()[1]:is_value_type() end)
    if not (vok and vt == false) then return no("acq_param") end
    if not verify_field(sdk_, ACQ_TYPE, "_WeaponInfo", WI_TYPE) then return no("acq_WeaponInfo") end
    if not (verify_field(sdk_, WI_TYPE, "_ID", "System.UInt32")
            and verify_field(sdk_, WI_TYPE, "_RemainingBulletNum", "System.Int32")) then return no("wi_fields") end
    S.qty_ok = verify_field(sdk_, ACQ_TYPE, "_ItemQuantityInfo", QTY_TYPE)
        and verify_field(sdk_, QTY_TYPE, "_ID", "System.UInt32", true)
    if pcall(sdk_.hook, md, make_panel_pre(), panel_post) then S.panel = "armed"
    else S.panel, S.panel_blocker = "hook_failed", "hook_failed" end
end

-- deps (weapon_pickup_observer): sdk, thread, call_original, clock, ready (replacement methods armed), go_of(driver),
-- go_tr(go), comp_go(component), component(go, systype), position(go) -> {x,y,z}, owned(ids) -> {id = bool},
-- slotted(id) / is_max(id) -> bool|nil, emit(event), excluded(w) -> bool,
-- bullets(o) -> positive bullets (cache, generateNewWeapon, measured table)|nil.
-- opts: mesh_swap, block_full, panel (default true).
-- Per instance, inside the isInteractable PRE: WeaponInspectAreaTriggerHolder._WeaponID and
-- WeaponResidentEffectController._WeaponID are set W -> O (verified set_field) and the model meshes and materials
-- are swapped to O's resources (cached per path, all or nothing, with revert). The POST only turns the result into
-- "not interactable" for an as-owned rack whose slotted O is at full ammo. A second hook, ui3010.setItemInfo PRE,
-- rewrites the Weapon Data panel's item W -> O for the focused rack. When W becomes owned the instance is restored
-- on its next evaluation. M.frame only draws markers: no game call, one read of the markers file per second.
function M.install(sdk_, deps, opts)
    if S.state ~= "off" then return M.block() end
    S.state = "pending"
    if type(opts) == "table" then
        if opts.mesh_swap == false then S.opts.mesh_swap = false end
        if opts.block_full == false then S.opts.block_full = false end
        if opts.panel == false then S.opts.panel = false end
        if opts.effect_refresh == false then S.opts.effect_refresh = false end
        if opts.preload == false then S.opts.preload = false end
        if opts.holder_acquired == false then S.opts.holder_acquired = false end
        if opts.mesh_reenable == true then S.opts.mesh_reenable = true end   -- default off
        if opts.rebind == false then S.opts.rebind = false end
        if type(opts.bind_delay) == "number" and opts.bind_delay >= 0 then S.opts.bind_delay = opts.bind_delay end
    end
    local ok, err = pcall(function()
        if type(sdk_) ~= "table" or type(deps) ~= "table" or type(sdk_.hook) ~= "function"
                or type(sdk_.to_managed_object) ~= "function" or type(sdk_.to_int64) ~= "function" then
            S.state, S.blocker = "failed", "sdk_unavailable"
            return
        end
        D = deps
        local md = resolve(sdk_, RACK_TYPE, "isInteractable(app.InteractTrigger)", "isInteractable")
        if not verify(md, { "app.InteractTrigger" }, "System.Boolean", RACK_TYPE, false) then
            S.state, S.blocker, S.hook = "failed", "interactable_unverified", "unverified"
            return
        end
        local tok, tvt = pcall(function() return md:get_param_types()[1]:is_value_type() end)
        local trig_ref = tok and tvt == false
        -- inspect signal: trigger arg readable + _IsInspectable (required), IsViewItemInfo backing field (optional)
        if trig_ref and verify_field(sdk_, TRIGGER_TYPE, "_IsInspectable", "System.Boolean") then
            S.inspect = "armed"
            S.view = verify_field(sdk_, TRIGGER_TYPE, VIEW_FIELD, "System.Boolean")
        else
            S.inspect = "unverified"
        end
        S.unit = verify_field(sdk_, EFFECT_TYPE, "_UnitType", { UNIT_PAT })
        T.holder, T.effect, T.core = typeof(sdk_, HOLDER_TYPE), typeof(sdk_, EFFECT_TYPE), typeof(sdk_, CORE_TYPE)
        S.ctx_ok = T.core ~= nil and verify_field(sdk_, CORE_TYPE, "_ContextID", "app.ContextID")
            and verify_field(sdk_, "app.ContextID", "_RawID", "System.Guid", true)
        -- per-instance field rewrite (needs the replacement methods for the slot/ammo reads)
        if deps.ready ~= true then
            S.fields, S.field_blocker = "unverified", "replace_unverified"
        elseif T.holder == nil or T.effect == nil then
            S.fields, S.field_blocker = "unverified", "typeof"
        elseif not verify_field(sdk_, HOLDER_TYPE, "_WeaponID", "System.UInt32") then
            S.fields, S.field_blocker = "unverified", "holder_WeaponID"
        elseif not verify_field(sdk_, EFFECT_TYPE, "_WeaponID", "System.UInt32") then
            S.fields, S.field_blocker = "unverified", "effect_WeaponID"
        else
            S.fields = "armed"
        end
        -- mesh swap (optional; only on top of the field rewrite)
        if not S.opts.mesh_swap then
            S.mesh = "off"
        elseif S.fields ~= "armed" then
            S.mesh, S.mesh_blocker = "unverified", "fields_unverified"
        elseif type(sdk_.create_resource) ~= "function" then
            S.mesh, S.mesh_blocker = "unverified", "create_resource"
        else
            T.mesh = typeof(sdk_, MESH_TYPE)
            S.mesh = (T.mesh ~= nil) and "armed" or "unverified"
            if T.mesh == nil then S.mesh_blocker = "typeof_mesh" end
            for _, s in ipairs(MESH_SPECS) do
                if S.mesh == "armed" then
                    local m = resolve(sdk_, s[2], s[3], s[4])
                    if verify(m, s[5], s[6], s[7], false) then MD[s[1]] = m
                    else S.mesh, S.mesh_blocker, MD = "unverified", s[1], {} end
                end
            end
            -- optional: readiness of the asynchronously loaded swapped-in resource (unverified -> no refresh only)
            if S.mesh == "armed" then
                local m = resolve(sdk_, MESH_TYPE, "get_MeshReady()", "get_MeshReady")
                if verify(m, {}, "System.Boolean", MESH_TYPE, false) then MD.mesh_ready, S.mr_ok = m, true
                else S.mr_blocker = "mesh_ready" end
                -- optional decider logging only: material readiness (unverified -> '?' in mesh_ready_probe)
                local mt = resolve(sdk_, MESH_TYPE, "get_MaterialReady()", "get_MaterialReady")
                if verify(mt, {}, "System.Boolean", nil, false) then MD.mat_ready, S.mp_ok = mt, true end
            end
        end
        -- preload of the owned weapon's rack prefab (optional; unverified -> immediate swap)
        if not S.opts.preload then
            S.preload = "off"
        elseif S.mesh ~= "armed" then
            S.preload, S.preload_blocker = "unverified", "mesh_unverified"
        elseif type(sdk_.get_managed_singleton) ~= "function" then
            S.preload, S.preload_blocker = "unverified", "get_managed_singleton"
        else
            -- the game's own ref-counted prop prefab loader: app.PropManager.getCatalogItem -> app.PrefabController
            S.preload = "armed"
            for _, s in ipairs(PC_SPECS) do
                if S.preload == "armed" then
                    local m = resolve(sdk_, s[2], s[3], s[4])
                    if verify(m, s[5], s[6], s[7], false) then MD[s[1]] = m
                    else S.preload, S.preload_blocker = "unverified", s[4] end
                end
            end
            if S.preload ~= "armed" then
                for _, s in ipairs(PC_SPECS) do MD[s[1]] = nil end
            else                                        -- informational only
                local rc = resolve(sdk_, PC_TYPE, "get_RefCount()", "get_RefCount")
                if verify(rc, {}, "System.Int32", PC_TYPE, false) then MD.pc_refcount = rc end
            end
        end
        -- one-time Mesh disable/enable toggle for a swapped mesh that stays not ready (optional; default off)
        if not S.opts.mesh_reenable then
            S.me = "off"
        elseif S.mesh ~= "armed" or not S.mr_ok then
            S.me, S.me_blocker = "unverified", (S.mesh ~= "armed") and "mesh_unverified" or "mesh_ready"
        else
            local se = resolve(sdk_, MESH_TYPE, "set_Enabled(System.Boolean)", "set_Enabled")
            local ge = resolve(sdk_, MESH_TYPE, "get_Enabled()", "get_Enabled")
            if not verify(se, { "System.Boolean" }, nil, nil, false) then
                S.me, S.me_blocker = "unverified", "set_Enabled"
            elseif not verify(ge, {}, "System.Boolean", nil, false) then
                S.me, S.me_blocker = "unverified", "get_Enabled"
            else MD.set_enabled, MD.get_enabled, S.me = se, ge, "armed" end
        end
        -- holder _IsAcquired (drives the orange "New" tag of the as-owned rack): written true after an as-owned apply
        if not S.opts.holder_acquired then
            S.holder_acq = "off"
        elseif S.fields ~= "armed" then
            S.holder_acq, S.holder_acq_blocker = "unverified", "fields_unverified"
        elseif not verify_field(sdk_, HOLDER_TYPE, "_IsAcquired", "System.Boolean") then
            S.holder_acq, S.holder_acq_blocker = "unverified", "holder_IsAcquired"
        else
            S.holder_acq = "armed"
        end
        -- effect refresh: app.WeaponResidentEffectController.onChangedItemSlotInfo(UInt32, Int32) after an as-owned
        -- apply (this piece only; unverified -> no call)
        if not S.opts.effect_refresh then
            S.refresh = "off"
        else
            local why = nil
            if S.fields ~= "armed" then why = "fields_unverified"
            else
                local m = resolve(sdk_, EFFECT_TYPE, "onChangedItemSlotInfo(System.UInt32, System.Int32)",
                                  "onChangedItemSlotInfo")
                if not verify(m, { "System.UInt32", "System.Int32" }, "System.Void", EFFECT_TYPE, false) then
                    why = "method"
                elseif not verify_field(sdk_, EFFECT_TYPE, "_IsAcquired", "System.Boolean") then
                    why = "field_IsAcquired"
                else
                    local hok, hgood = pcall(function()
                        local f = sdk_.find_type_definition(EFFECT_TYPE):get_field("_EffectHandle")
                        return f ~= nil and f:is_static() == false and f:get_type():is_value_type() == false
                    end)
                    if hok and hgood == true then MD.refresh = m else why = "field_EffectHandle" end
                end
            end
            if why == nil then S.refresh = "armed" else S.refresh, S.refresh_blocker = "unverified", why end
        end
        -- interaction block (POST false)
        if not S.opts.block_full then
            S.block = "off"
        elseif S.fields ~= "armed" or deps.thread == nil or type(sdk_.to_ptr) ~= "function" then
            S.block = "unverified"
        else
            local pok, fp = pcall(sdk_.to_ptr, false)
            if pok and fp ~= nil then S.false_ptr, S.block = fp, "armed" else S.block = "unverified" end
        end
        if pcall(sdk_.hook, md, make_pre(), make_post()) then
            S.hook, S.state, S.blocker = "armed", "armed", nil
            install_panel(sdk_, deps)
        else
            S.hook, S.state, S.blocker = "hook_failed", "failed", "hook_failed"
        end
    end)
    if not ok then
        S.state, S.blocker = "failed", "install_error"
        S.last_error = short(err)
    end
    return M.block()
end

-- ---------------------------------------------------------------------------
-- Reads inside the hook
-- ---------------------------------------------------------------------------
local function to_key(ptr)
    local ok, v = pcall(D.sdk.to_int64, ptr)
    if ok and type(v) == "number" and v == v and v ~= 0 then return v end
    return nil
end

local function to_obj(ptr)
    local ok, v = pcall(D.sdk.to_managed_object, ptr)
    if ok then return v end
    return nil
end

local function component(go, st)
    if go == nil or st == nil then return nil end
    local ok, c = pcall(D.component, go, st)
    if ok then return c end
    return nil
end

local function owned(now)
    if S.own == nil or S.own_t == nil or now < S.own_t or now - S.own_t >= OWN_TTL then
        S.own_t = now
        if S.own_q == nil then           -- ORDER + the Pulse Carbine (primary weapon block: D.owned reports it
            S.own_q = {}                 -- owned when the key says false -> desire 'vanilla'; never a candidate)
            for i, c in ipairs(ORDER) do S.own_q[i] = c end
            S.own_q[#S.own_q + 1] = 1028629837
        end
        local ok, m = pcall(D.owned, S.own_q)
        S.own = (ok and type(m) == "table") and m or {}
    end
    return S.own
end

local function slotted(c, now)
    if S.slot_t == nil or now < S.slot_t or now - S.slot_t >= SLOT_TTL then S.slot, S.slot_t = {}, now end
    local v = S.slot[c]
    if v == nil then
        local ok, r = pcall(D.slotted, c)
        v = (ok and type(r) == "boolean") and r or "unknown"
        S.slot[c] = v
    end
    if v == "unknown" then return nil end
    return v
end

local function read_ctx(go)
    if not S.ctx_ok then return nil end
    local core = component(go, T.core)
    if rtype(core) ~= CORE_TYPE then return nil end
    local s = reflect.guid_string(field(field(core, "_ContextID"), "_RawID"))
    if type(s) ~= "string" then return nil end
    s = string.lower(s)
    if s == ZERO_GUID or not string.find(s, GUID_PATTERN) then return nil end
    return s
end

local function read_unit(go)
    if not S.unit then return nil end
    local v = field(component(go, T.effect), "_UnitType")
    if type(v) == "number" and v == math.floor(v) and v >= 0 and v <= 3 then return v end
    return nil
end

local function read_trigger(args)
    local trig = to_obj(args[3])
    if rtype(trig) ~= TRIGGER_TYPE then return nil end
    return trig
end

local function read_icon_y(trig)
    local off = field(field(trig, "_Param"), "_FloatIconOffset")
    local ok, y = pcall(function() return off.y end)
    if ok and finite(y) and math.abs(y) <= 10 then return y end
    return 1.0                                  -- default (Stasis rack _FloatIconOffset (0,1,0))
end

local function sample_camera(now)
    S.cam_t = now
    local gpc = D.sdk.get_primary_camera
    if type(gpc) ~= "function" then return end
    local ok, cam = pcall(gpc)
    if not ok or cam == nil then return end
    local gok, go = pcall(D.comp_go, cam)
    if not gok or go == nil then return end
    local pok, p = pcall(D.position, go)
    if pok and type(p) == "table" and finite(p[1]) and finite(p[2]) and finite(p[3]) then
        S.cam, S.cam_ok_t = { p[1], p[2], p[3] }, now
    end
end

-- ---------------------------------------------------------------------------
-- Writes inside the hook (fields: the module's only set_field; meshes: verified setters on created holders)
-- ---------------------------------------------------------------------------
local function wset(obj, name, v)
    return (pcall(function() obj:set_field(name, v) end))
end

-- inst.shown with a per-weapon count of instances showing O (S.shown_w[W]: the panel hook's cheap pre-filter).
local function set_shown(inst, o)
    local w = inst.w
    if inst.shown ~= nil and w ~= nil then
        local c = (S.shown_w[w] or 1) - 1
        S.shown_w[w] = (c > 0) and c or nil
    end
    inst.shown = o
    if o ~= nil and w ~= nil then S.shown_w[w] = (S.shown_w[w] or 0) + 1 end
end

-- holder + effect _WeaponID from -> to, all-or-nothing (read-back; a failed write restores `from` on both).
local function rewrite_fields(holder, effect, from, to)
    if u32(field(holder, "_WeaponID")) ~= from or u32(field(effect, "_WeaponID")) ~= from then
        return false, "field_mismatch"
    end
    local ok = wset(holder, "_WeaponID", to) and wset(effect, "_WeaponID", to)
    if ok and u32(field(holder, "_WeaponID")) == to and u32(field(effect, "_WeaponID")) == to then return true end
    wset(holder, "_WeaponID", from)
    wset(effect, "_WeaponID", from)
    return false, "write_unverified"
end

-- Holder _IsAcquired write with read-back (drives the "New" tag; onChangedItemSlotInfo is never called).
local function set_acquired(holder, v)
    return wset(holder, "_IsAcquired", v) and bool(field(holder, "_IsAcquired")) == v
end

-- After a verified as-owned apply: _IsAcquired = true (W's original value remembered for the restore).
local function holder_acquired(inst, holder, now)
    if S.holder_acq ~= "armed" then return end
    if inst.hacq_orig == nil then
        local cur = bool(field(holder, "_IsAcquired"))
        if cur == nil then S.ha_fail = S.ha_fail + 1; log("holder_acquired", inst, "failed", now); return end
        inst.hacq_orig = cur
    end
    if set_acquired(holder, true) then
        S.ha_ok = S.ha_ok + 1
        log("holder_acquired", inst, "ok", now)
    else
        set_acquired(holder, inst.hacq_orig)
        S.ha_fail = S.ha_fail + 1
        log("holder_acquired", inst, "failed", now)
    end
end

local function mcall(md, obj, arg)
    if md == nil or obj == nil then return false, nil end
    local ok, v = pcall(function()
        if arg == nil then return md:call(obj) end
        return md:call(obj, arg)
    end)
    if ok then return true, v end
    return false, nil
end

local function holder_path(md, h)
    if h == nil then return nil end
    local ok, p = mcall(md, h)
    if ok and type(p) == "string" and #p > 0 and #p <= 260 then return p end
    return nil
end

-- Mesh components below the rack root (children and grandchildren, <= MESH_NODES nodes, fixed walk order).
-- Second result: the GameObject name of each mesh (lower case; false when unreadable) -- the role of the mesh.
local function collect_meshes(go)
    local out, names = {}, {}
    local ok, tr = pcall(D.go_tr, go)
    if not ok or tr == nil then return out, names end
    local visited = 0
    local function walk(t, depth)
        local _, c = mcall(MD.child, t)
        while c ~= nil and visited < MESH_NODES do
            visited = visited + 1
            local gok, cgo = pcall(D.comp_go, c)
            local mesh = (gok and cgo ~= nil) and component(cgo, T.mesh) or nil
            if mesh ~= nil and rtype(mesh) == MESH_TYPE then
                out[#out + 1] = mesh
                local nok, nm = pcall(function() return cgo:call("get_Name") end)
                names[#out] = (nok and type(nm) == "string") and string.lower(nm) or false
            end
            if depth < 2 then walk(c, depth + 1) end
            local _, nx = mcall(MD.next, c)
            c = nx
        end
    end
    walk(tr, 1)
    return out, names
end

-- Role of the i-th rack mesh: GameObject name containing "outline" -> outline, else body; name unreadable -> walk
-- order (ChildObject body first, its outline child second).
local function mesh_role(names, i, n)
    local nm = names[i]
    if type(nm) == "string" then return string.find(nm, "outline", 1, true) and "outline" or "body" end
    return (n >= 2 and i >= 2) and "outline" or "body"
end

-- Cached holder for a resource path (one per path; a failed path is cached as false and never retried).
local function holder_for(res_type, holder_type, path_md, path)
    local key = string.lower(path)
    local h = S.res[key]
    if h ~= nil then return h or nil end
    if S.res_n >= RES_CAP then return nil end
    S.res_n = S.res_n + 1
    S.res[key] = false
    local ok, hh = pcall(function()
        local r = D.sdk.create_resource(res_type, path)
        if r == nil then return nil end
        r = r:add_ref()
        if r == nil then return nil end
        local x = r:create_holder(holder_type)
        if x == nil then return nil end
        return x:add_ref()
    end)
    if not ok or hh == nil then return nil end
    local p = holder_path(path_md, hh)
    if p == nil or string.lower(p) ~= key then return nil end
    S.res[key] = hh
    return hh
end

local function set_pair(c, mh, mt)
    local a = mcall(MD.set_mesh, c, mh)
    local b = a and mcall(MD.set_mat, c, mt)
    return a and b
end

local function shows(c, mp, tp)
    local _, mh = mcall(MD.get_mesh, c)
    local _, mt = mcall(MD.get_mat, c)
    local a, b = holder_path(MD.mesh_path, mh), holder_path(MD.mat_path, mt)
    return a ~= nil and b ~= nil and string.lower(a) == string.lower(mp) and string.lower(b) == string.lower(tp)
end

-- O's holders for one rack mesh role from the canonical table (cached per path by holder_for):
-- mesh holder, material holder, mesh path, mdf2 path; all nil when O has no such role.
local function o_holders(o, role)
    local mp, tp = M.o_paths(o, role)
    if mp == nil then return nil, nil, nil, nil end
    local nh = holder_for(MESH_RES, MESH_HOLDER, MD.mesh_path, mp)
    local nm = nh and holder_for(MAT_RES, MAT_HOLDER, MD.mat_path, tp) or nil
    return nh, nm, mp, tp
end

-- Early create: O's holders are created (and cached) as soon as O is chosen; the first creation per O is stamped
-- (S.t_created) -- the bind waits BIND_DELAY after it (the Mesh component judges readiness at bind time).
local function early_create(o, now)
    local good = true
    for _, role in ipairs({ "body", "outline" }) do
        local nh, nm, mp = o_holders(o, role)
        if mp ~= nil and (nh == nil or nm == nil) then good = false end
    end
    if S.t_created[o] == nil then S.t_created[o] = now end
    return good
end

local function clip(s, n) return (#s > n) and string.sub(s, 1, n) or s end

-- One `o_paths` (the exact canonical strings) and one `w_paths` (W's raw get_ResourcePath strings) line per O action.
local function log_paths(inst, go, o, now)
    local parts = {}
    for _, role in ipairs({ "body", "outline" }) do
        local mp, tp = M.o_paths(o, role)
        parts[#parts + 1] = role .. "=" .. (mp ~= nil and (mp .. " " .. tp) or "none")
    end
    log("o_paths", inst, clip(table.concat(parts, " | "), 520), now)
    local w = {}
    if inst.orig ~= nil then
        for i, p in ipairs(inst.orig) do w[i] = tostring(p.op) .. " " .. tostring(p.ot) end
    else
        for i, c in ipairs((collect_meshes(go))) do
            local _, mh = mcall(MD.get_mesh, c)
            local _, mt = mcall(MD.get_mat, c)
            w[i] = tostring(holder_path(MD.mesh_path, mh)) .. " " .. tostring(holder_path(MD.mat_path, mt))
        end
    end
    log("w_paths", inst, clip(table.concat(w, " | "), 520), now)
end

-- Rack meshes to O's resources (canonical table; role by GameObject name; a role O lacks stays unchanged).
-- All-or-nothing; any failure reverts what was set. `from` is only informational.
local off_apply   -- forward (defined below mesh_restore)
local function mesh_swap(inst, go, from, to)
    local comps, names = collect_meshes(go)
    if #comps == 0 then return "no_mesh" end
    local plan, nb = {}, 0
    for i, c in ipairs(comps) do
        local _, mh = mcall(MD.get_mesh, c)
        local _, mt = mcall(MD.get_mat, c)
        local op, ot = holder_path(MD.mesh_path, mh), holder_path(MD.mat_path, mt)
        if op == nil or ot == nil then return "holder_unreadable" end
        plan[i] = { c = c, mh = mh, mt = mt, op = op, ot = ot, i = i, role = mesh_role(names, i, #comps) }
    end
    for _, p in ipairs(plan) do
        p.nh, p.nm, p.np, p.nt = o_holders(to, p.role)
        if p.np ~= nil then
            if p.nh == nil or p.nm == nil then return "create_failed" end
            nb = nb + 1
        end
    end
    if nb == 0 then return "no_o_mesh" end
    if inst.orig == nil then                    -- W's own holders, kept (add_ref) for a later restore
        local orig = {}
        for i, p in ipairs(plan) do
            pcall(function() p.mh:add_ref() end)
            pcall(function() p.mt:add_ref() end)
            orig[i] = { mh = p.mh, mt = p.mt, op = p.op, ot = p.ot }
        end
        inst.orig = orig
    end
    local done, good = 0, true
    for i, p in ipairs(plan) do
        if p.np ~= nil then
            done = i
            if not (set_pair(p.c, p.nh, p.nm) and shows(p.c, p.np, p.nt)) then good = false; break end
        end
    end
    if good then
        local bound = {}
        for _, p in ipairs(plan) do
            if p.np ~= nil then bound[#bound + 1] = { i = p.i, nh = p.nh, nm = p.nm, np = p.np, nt = p.nt } end
        end
        inst.obind = bound
        pcall(off_apply, inst, go, to)
        return "swapped"
    end
    local back = true
    for i = 1, done do
        local p = plan[i]
        if p.np ~= nil and not (set_pair(p.c, p.mh, p.mt) and shows(p.c, p.op, p.ot)) then back = false end
    end
    return back and "reverted" or "revert_failed"
end

local function mr_clear(inst)
    if inst.mr_t0 ~= nil then
        inst.mr_t0 = nil
        S.mr_pending = math.max(0, S.mr_pending - 1)
    end
end

-- Decider logging (bounded: the first PROBE_MAX swapped instances per boot): "<tag> m=<MeshReady true>/<n>
-- t=<MaterialReady true>/<n>", '?' where unreadable or unverified. Read-only getter calls.
local function probe_count(md, comps)
    if md == nil then return "?" end
    local n = 0
    for _, c in ipairs(comps) do
        local ok, r = mcall(md, c)
        if not ok or type(r) ~= "boolean" then return "?" end
        if r then n = n + 1 end
    end
    return tostring(n)
end

local function probe(inst, comps, tag, now)
    log("mesh_ready_probe", inst, string.format("%s m=%s/%d t=%s/%d", tag, probe_count(MD.mesh_ready, comps), #comps,
        probe_count(MD.mat_ready, comps), #comps), now)
end

local function hkey(h)
    if h == nil then return nil end
    local ok, a = pcall(function() return h:get_address() end)
    if ok and type(a) == "number" and a ~= 0 then return a end
    return h
end

-- One effect refresh (pcall'd by the caller): call controller.onChangedItemSlotInfo(O, 0) once per instance per O
-- while the controller's _IsAcquired reads false; post-check _IsAcquired true + a new _EffectHandle object.
local function refresh_body(inst, go, effect, o, now)
    if u32(field(effect, "_WeaponID")) ~= o then log("effect_refresh", inst, "id_mismatch", now); return end
    local acq = bool(field(effect, "_IsAcquired"))
    if acq == true then log("effect_refresh", inst, "skipped_acquired", now); return end
    if acq == nil then S.rf_fail = S.rf_fail + 1; log("effect_refresh", inst, "error", now); return end
    if owned(now)[o] ~= true then log("effect_refresh", inst, "not_owned", now); return end
    local before = hkey(field(effect, "_EffectHandle"))
    local ok = pcall(MD.refresh.call, MD.refresh, effect, o, 0)
    local reason = "failed"
    if ok then
        local after = hkey(field(effect, "_EffectHandle"))
        if bool(field(effect, "_IsAcquired")) == true and after ~= nil and after ~= before then reason = "ok"
        else reason = "no_change" end
    end
    if reason == "ok" then S.rf_ok = S.rf_ok + 1 else S.rf_fail = S.rf_fail + 1 end
    log("effect_refresh", inst, reason, now)
    if inst.mp == true then probe(inst, collect_meshes(go), "post O", now) end
end

local function effect_refresh(inst, go, effect, o, now)
    if S.refresh ~= "armed" or inst.rf_o == o then return end
    inst.rf_o = o
    local ok = pcall(refresh_body, inst, go, effect, o, now)
    if not ok then S.rf_fail = S.rf_fail + 1; log("effect_refresh", inst, "error", now) end
end

-- One-time Mesh set_Enabled(false) -> set_Enabled(true) per swapped mesh (caller: swapped, shown, not taken, still not
-- MeshReady 1 s after the swap). Never leaves a mesh disabled: a failed enable is retried once (mesh_reenable_failed).
local function mesh_reenable(inst, comps, now)
    local good, n = true, 0
    for _, c in ipairs(comps) do
        local okr, was = mcall(MD.get_enabled, c)
        if okr and was == true then              -- only meshes that are on: never turn on a mesh the game keeps off
            n = n + 1
            mcall(MD.set_enabled, c, false)
            mcall(MD.set_enabled, c, true)
            local _, en = mcall(MD.get_enabled, c)
            if en ~= true then                   -- left off: retried by mesh_reenable_retry on the next polls
                good = false
                inst.me_off = inst.me_off or {}
                inst.me_off[#inst.me_off + 1] = c
            end
        end
    end
    if good then S.me_ok = S.me_ok + 1
    else S.me_fail = S.me_fail + 1; log("mesh_reenable_failed", inst, "set_Enabled(true)", now) end
    log("mesh_reenable", inst, (n == 0 and "skipped") or (good and "ok") or "failed", now)
end

-- Meshes our toggle left disabled: set_Enabled(true) again on each poll, at most 5 rounds.
local function mesh_reenable_retry(inst, now)
    local left = {}
    for _, c in ipairs(inst.me_off) do
        mcall(MD.set_enabled, c, true)
        local _, en = mcall(MD.get_enabled, c)
        if en ~= true then left[#left + 1] = c end
    end
    inst.me_rt = (inst.me_rt or 0) + 1
    if #left == 0 then inst.me_off = nil; log("mesh_reenable", inst, "retry_ok", now)
    elseif inst.me_rt >= 5 then inst.me_off = nil; log("mesh_reenable_failed", inst, "gave_up", now)
    else inst.me_off = left end
end

-- Poll the swapped meshes' get_MeshReady (throttled by the caller). All ready -> re-apply the holders/materials the
-- meshes already carry (setMesh/set_Material with the same holders, read back by path) so the renderer picks up the
-- now-loaded resource; not ready past MR_TIMEOUT -> mesh_not_ready, no further polling. Bounded, never loops.
local function mesh_refresh(inst, go, now)
    inst.mr_poll = now
    if inst.me_off ~= nil then mesh_reenable_retry(inst, now) end
    if now < inst.mr_t0 or now - inst.mr_t0 >= MR_TIMEOUT then
        local waited = now >= inst.mr_t0 and now - inst.mr_t0 or 0
        mr_clear(inst)
        S.mr_timeout = S.mr_timeout + 1
        log("mesh_not_ready", inst, string.format("%.1fs", waited), now)
        if inst.mp == true and not inst.mp_done then
            inst.mp_done = true
            probe(inst, collect_meshes(go), "poll timeout", now)
        end
        return
    end
    local comps = collect_meshes(go)
    if #comps == 0 then return end
    if S.me == "armed" and not inst.me_done and now - inst.mr_t0 >= ME_DELAY then
        local nr = false
        for _, c in ipairs(comps) do
            local ok, r = mcall(MD.mesh_ready, c)
            if ok and r == false then nr = true end
        end
        if nr then
            inst.me_done, inst.me_pt = true, now
            mesh_reenable(inst, comps, now)
        end
    end
    if inst.me_pt ~= nil and now - inst.me_pt >= ME_DELAY then
        inst.me_pt = nil
        if inst.mp == true then probe(inst, comps, "reenable", now) end
    end
    for _, c in ipairs(comps) do
        local ok, r = mcall(MD.mesh_ready, c)
        if not ok or r ~= true then return end
    end
    if inst.mp == true and not inst.mp_done then
        inst.mp_done = true
        probe(inst, comps, "poll ready", now)
    end
    inst.mr_n = (inst.mr_n or 0) + 1
    local good = true
    for _, c in ipairs(comps) do
        local _, mh = mcall(MD.get_mesh, c)
        local _, mt = mcall(MD.get_mat, c)
        local a, b = holder_path(MD.mesh_path, mh), holder_path(MD.mat_path, mt)
        if a == nil or b == nil or not (set_pair(c, mh, mt) and shows(c, a, b)) then good = false end
    end
    if good then
        mr_clear(inst)
        S.mr_refresh = S.mr_refresh + 1
        log("mesh_refresh", inst, "ready", now)
    elseif inst.mr_n >= MR_MAX_REFRESH then
        mr_clear(inst)
        S.mr_fail = S.mr_fail + 1
        log("mesh_refresh", inst, "failed", now)
    end
end

-- Display offset (guarded, best effort): shifts the LocalPosition of each mesh node by M.display_offset(to), stores the
-- originals in inst.off_orig; off_restore puts them back. Any failure leaves the model unshifted (cosmetic only).
local function off_restore(inst)
    local saved = inst.off_orig
    inst.off_orig = nil
    if saved == nil then return end
    for _, s in ipairs(saved) do
        pcall(function()
            local v = s.tr:call("get_LocalPosition")
            v.x, v.y, v.z = s.x, s.y, s.z
            s.tr:call("set_LocalPosition", v)
        end)
    end
end

off_apply = function(inst, go, to)
    off_restore(inst)
    local dx, dy, dz = M.display_offset(to)
    if dx == 0 and dy == 0 and dz == 0 then return end
    local saved = {}
    local function addr(t)
        local ok, a = pcall(function() return t:get_address() end)
        return ok and a or nil
    end
    local done = {}
    pcall(function()
        for _, c in ipairs((collect_meshes(go))) do
            local cgo = D.comp_go(c)
            local tr = cgo ~= nil and D.go_tr(cgo) or nil
            -- a node below an already shifted node moves with it (local offsets stack): skip it; address
            -- unreadable -> only the first (top) node is shifted
            local skip = false
            if tr ~= nil and #saved > 0 then
                skip = true
                if addr(tr) ~= nil then
                    skip = false
                    local p = tr
                    for _ = 1, 4 do
                        local pok, pp = pcall(function() return p:call("get_Parent") end)
                        if not (pok and pp ~= nil) then break end
                        local a = addr(pp)
                        if a ~= nil and done[a] then skip = true; break end
                        p = pp
                    end
                end
            end
            if tr ~= nil and not skip then
                local a0 = addr(tr)
                if a0 ~= nil then done[a0] = true end
                local v = tr:call("get_LocalPosition")
                saved[#saved + 1] = { tr = tr, x = v.x, y = v.y, z = v.z }
                v.x, v.y, v.z = v.x + dx, v.y + dy, v.z + dz
                tr:call("set_LocalPosition", v)
            end
        end
    end)
    inst.off_orig = saved
    if not S.off_logged then
        S.off_logged = true
        log("display_offset", inst, "nodes=" .. #saved .. " to=" .. tostring(to), nil)
    end
end

local function mesh_restore(inst, go)
    off_restore(inst)
    if inst.orig == nil or inst.mesh_base == inst.w then return "none" end
    local comps = collect_meshes(go)
    if #comps ~= #inst.orig then return "restore_mismatch" end
    local good = true
    for i, c in ipairs(comps) do
        local o = inst.orig[i]
        if not (set_pair(c, o.mh, o.mt) and shows(c, o.op, o.ot)) then good = false end
    end
    return good and "restored" or "restore_failed"
end

-- ---------------------------------------------------------------------------
-- Per-instance decision (inside the hook)
-- ---------------------------------------------------------------------------
local function set_block(inst, on, now)
    on = on == true
    if (inst.block == true) == on then return end
    inst.block = on
    S.any_block = S.any_block + (on and 1 or -1)
    if S.any_block < 0 then S.any_block = 0 end
    log(on and "block_full" or "unblock", inst, nil, now)
end

-- Desired state: "vanilla" | "suppress" | "as_owned" (+ O, how) or nil (ownership unknown: keep the current state).
local function desire(inst, now)
    local w = inst.w
    -- racks stay vanilla inside a training sim (flag WEAPON_SIM_VANILLA_ENABLED in the observer's deps)
    local oks, sim = pcall(D.in_sim)
    if oks and sim == true then return "vanilla", nil, "training_sim" end
    local okx, ex = pcall(D.excluded, w)
    if okx and ex == true then return "vanilla", nil, "story_excluded" end
    if inst.unit ~= nil and CATEGORY[w] ~= nil and inst.unit ~= CATEGORY[w] then
        return "suppress", nil, "category_mismatch"
    end
    local own = owned(now)
    if own[w] == nil then return nil, nil, "ownership_unknown" end
    if own[w] == true then return "vanilla", nil, "already_owned" end
    local o, how = M.choose(w, own, function(c) return slotted(c, now) end,
                           M.seed_for(inst.ctx, inst.pos, inst.key))
    if o == nil then return "suppress", nil, how end
    return "as_owned", o, how
end

-- The game's own ref-counted prop prefab loader (app.PropManager.getCatalogItem(kind hash) ->
-- app.PrefabController) keeps O's rack-prefab resources loaded; runtime-created resources
-- alone never load. Per owned weapon O: cycle = addRef once -> poll get_Ready (deferral) ->
-- swap -> release once. Everything runs inside the game-called hook. release() is only ever
-- called for a ref we took (e.held) on a controller that is not destroyed. Returns "started"
-- (pending) | "ready" | "timeout" | "failed", or nil (not applicable: swap immediately).
local function pc_alive(ctrl)       -- true only when get_isDestroy reads false
    local ok, v = mcall(MD.pc_destroy, ctrl)
    return ok and v == false
end

local function pc_lookup(o)
    local okp, pm = pcall(D.sdk.get_managed_singleton, PM_TYPE)
    if not okp or pm == nil then return nil, "no_prop_manager" end
    local ok, c = mcall(MD.pc_catalog, pm, PRELOAD[o][1])
    if not ok or c == nil then return nil, "no_catalog_item" end
    return c
end

local function pc_ready(e)          -- true | false | nil (controller destroyed/unreadable)
    if e.ctrl == nil or not pc_alive(e.ctrl) then return nil end
    local ok, r = mcall(MD.pc_ready, e.ctrl)
    if ok and r == true then return true end
    if e.item ~= nil then                              -- the catalog prefab's own Ready (standby load)
        local oki, ri = pcall(function() return e.item:call("get_Ready") end)
        if oki and ri == true then return true end
    end
    return false
end

-- One addRef cycle start. Records the first cycle of O in preload_try. Returns true when we now hold one ref.
local function pc_cycle(e, o, inst, now)
    local first = e.cycles == 0
    local function note(txt)
        if first and #S.pf_tries < PF_TRY_MAX then S.pf_tries[#S.pf_tries + 1] = PRELOAD[o][2] .. ": " .. txt end
    end
    local ctrl, why = pc_lookup(o)
    if ctrl == nil then note("item=" .. why); return false end
    if not pc_alive(ctrl) then note("item=destroyed"); return false end
    local okp, path = mcall(MD.pc_path, ctrl)
    local ptxt = (okp and type(path) == "string") and string.sub(path, 1, 60) or "?"
    local ref = "?"
    if MD.pc_refcount ~= nil then
        local okr, rc = mcall(MD.pc_refcount, ctrl)
        if okr then ref = tostring(rc) end
    end
    if not mcall(MD.pc_addref, ctrl) then
        note("item=ok path=" .. ptxt .. " ref=" .. ref .. " addRef=err"); return false
    end
    e.held, e.ctrl = true, ctrl
    e.cycles = e.cycles + 1
    local okk, kept = pcall(function() return ctrl:add_ref() end)    -- keep the Lua object's managed reference
    if okk and kept ~= nil then e.ctrl = kept end
    -- addRef alone never makes the controller Ready (ref 0 -> 1). The game-owned via.Prefab of
    -- the catalog entry (path set by the game) -> set_Standby(true) by name starts the
    -- standby load.
    local sb = "none"
    local oki, item = pcall(function() return ctrl:call("get_Item") end)
    if oki and item ~= nil then
        e.item = item
        local oks, err = pcall(function() return item:call("set_Standby", true) end)
        sb = oks and "ok" or ("err:" .. string.sub(tostring(err), 1, 40))
    elseif not oki then
        sb = "item_err:" .. string.sub(tostring(item), 1, 40)
    end
    local okq, rd = mcall(MD.pc_ready, ctrl)
    note("item=ok path=" .. ptxt .. " ref=" .. ref .. " addRef=ok ready="
         .. ((okq and type(rd) == "boolean") and tostring(rd) or "?")
         .. " standby=" .. sb)
    return true
end

local function pc_release(e, inst, now)
    if not e.held then return end
    local ctrl = e.ctrl
    e.held, e.ctrl = false, nil
    if ctrl ~= nil and pc_alive(ctrl) then      -- destroyed: the record is dropped without calling release
        mcall(MD.pc_release, ctrl)
        S.pl_n.released = S.pl_n.released + 1
        log("preload", inst, "released", now)
    end
end

local function preload_state(o, inst, now)
    if S.preload ~= "armed" or PRELOAD[o] == nil then return nil end
    local e = S.pl[o]
    if e == nil then e = { st = "idle", cycles = 0 }; S.pl[o] = e end
    if e.st == "idle" or e.st == "released" then
        if e.cycles >= PRELOAD_CYCLES then
            e.st = "failed"
            S.pl_n.failed = S.pl_n.failed + 1
            log("preload", inst, "failed", now)
        elseif pc_cycle(e, o, inst, now) then
            e.st, e.t0 = "started", now
            S.pl_n.started = S.pl_n.started + 1
            log("preload", inst, "started", now)
        else                                         -- catalog miss / addRef error: retried by the late re-check
            e.st, e.tr, e.miss = "timeout", now, true
            S.pl_n.failed = S.pl_n.failed + 1
            log("preload", inst, "miss", now)
        end
    elseif e.st == "timeout" and (now < e.tr or now - e.tr >= PRELOAD_RECHECK) then
        e.tr = now                                   -- throttled late check: a later Ready still swaps
        local c = pc_lookup(o)
        local ok, r = nil, nil
        local alive = c ~= nil and pc_alive(c)
        if alive then ok, r = mcall(MD.pc_ready, c) end
        if (ok and r == true) or (e.miss and alive) then
            e.miss = nil
            if e.cycles >= PRELOAD_CYCLES then
                e.st = "failed"
                S.pl_n.failed = S.pl_n.failed + 1
                log("preload", inst, "failed", now)
            elseif pc_cycle(e, o, inst, now) then
                e.st, e.t0, e.late = "started", now, true
            end
        end
    end
    if e.st == "started" then
        local r = pc_ready(e)
        if r == nil then                             -- destroyed under us: drop the record, never release
            e.held, e.ctrl, e.st = false, nil, "failed"
            S.pl_n.failed = S.pl_n.failed + 1
            log("preload", inst, "failed", now)
        elseif r then
            e.st = "ready"
            S.pl_n.ready = S.pl_n.ready + 1
            log("preload", inst, e.late and "ready_late" or "ready", now)
            e.late = nil
        elseif now < e.t0 or now - e.t0 >= PRELOAD_TIMEOUT then
            pc_release(e, inst, now)                 -- timeout: balance our addRef; late re-checks start a new cycle
            e.st, e.tr, e.late = "timeout", now, nil
            S.pl_n.timeout = S.pl_n.timeout + 1
            log("preload", inst, "timeout", now)
        end
    elseif e.st == "ready" and e.held and pc_ready(e) == nil then
        e.held, e.ctrl, e.st = false, nil, "failed"
        S.pl_n.failed = S.pl_n.failed + 1
        log("preload", inst, "failed", now)
    end
    return e.st
end

-- After a swap / clear of a pending instance: balance our ref once no live deferred instance of O is left.
local function preload_settle(o, now)
    local e = o ~= nil and S.pl[o] or nil
    -- Ready: keep our single ref for the session (<= 1 per O; later racks swap at once, nothing unloads under them)
    if e == nil or not e.held or e.st ~= "started" then return end
    for _, i in pairs(S.inst) do
        if i.pm == o and not i.taken and not i.dead then return end
    end
    pc_release(e, nil, now)
    e.st = "released"
end

-- The mesh swap proper (W -> O) plus the readiness probes and the refresh poll arming.
local function do_mesh_swap(inst, go, o, now)
    local from = inst.mesh_base or inst.w
    if inst.mp == nil and from ~= o and (S.mr_ok or S.mp_ok) then
        if S.mp_n < PROBE_MAX then
            S.mp_n, inst.mp = S.mp_n + 1, true
            probe(inst, collect_meshes(go), "pre W", now)       -- W control, before the swap
        else
            inst.mp = false
        end
    end
    local r = (from == o) and "swapped" or mesh_swap(inst, go, from, o)
    mr_clear(inst)
    if r == "swapped" then
        inst.mesh_base = o
        if S.mr_ok and from ~= o then            -- the swapped-in resources load asynchronously: refresh when ready
            inst.mr_t0, inst.mr_poll, inst.mr_n = now, now, 0
            S.mr_pending = S.mr_pending + 1
            if S.opts.rebind then                -- not ready at +2 s: W's holders back, O's again (rebind_step)
                inst.rb = { n = 0, t = now, o = o, stage = "idle", poll = now }
            end
        end
    elseif r == "revert_failed" then inst.mesh_base = nil end   -- mixed W/O meshes: a restore uses inst.orig
    inst.mesh = r
    return r
end

-- true unless a bound mesh reads get_MeshReady false (unreadable counts as ready: never loops on it).
local function bound_ready(inst, comps)
    for _, b in ipairs(inst.obind or {}) do
        local c = comps[b.i]
        if c == nil then return false end
        local ok, r = mcall(MD.mesh_ready, c)
        if ok and r == false then return false end
    end
    return true
end

-- Bound meshes -> O's holders (to_o) or W's kept original holders; read back by path.
local function rebind_set(inst, comps, to_o)
    local good = true
    for _, b in ipairs(inst.obind or {}) do
        local c, w = comps[b.i], inst.orig and inst.orig[b.i]
        if c == nil then good = false
        elseif to_o then
            if not (set_pair(c, b.nh, b.nm) and shows(c, b.np, b.nt)) then good = false end
        elseif w == nil or not (set_pair(c, w.mh, w.mt) and shows(c, w.op, w.ot)) then
            good = false
        end
    end
    return good
end

-- After the last cycle (or a failed set): W's model back for good -- never an empty rack.
local function rebind_giveup(inst, go, now, why)
    inst.rb = nil
    mr_clear(inst)
    S.rb_giveup = S.rb_giveup + 1
    local m = mesh_restore(inst, go)
    if m == "restored" then inst.mesh_base = inst.w end
    inst.obind = nil
    inst.mesh = (m == "restored") and "gave_up" or m
    log("mesh_giveup", inst, why .. ":" .. m, now)
end

-- Re-bind cycles (throttled by the caller, never for a taken instance, one step per call). The Mesh judges readiness
-- at bind time: at +2 / +5 / +15 s after the previous bind, still get_MeshReady false -> W's original holders, and on a
-- later poll (>= RB.gap s) O's again; after cycle 3 one more check (+RB.at[4] s) then mesh_giveup.
local function rebind_step(inst, go, now)
    local rb = inst.rb
    rb.poll = now
    if inst.shown ~= rb.o or inst.mesh_base ~= rb.o or inst.obind == nil then inst.rb = nil; return end
    local comps = collect_meshes(go)
    -- index-based re-set needs the same Mesh layout as at the swap (else W/O holders could land on the wrong mesh)
    if inst.orig == nil or #comps ~= #inst.orig then rebind_giveup(inst, go, now, "layout"); return end
    if rb.stage == "w" then
        if now >= rb.tw and now - rb.tw < RB.gap then return end
        rb.stage, rb.t = "idle", now
        if not rebind_set(inst, comps, true) then rebind_giveup(inst, go, now, "rebind_set") end
        return
    end
    if now >= rb.t and now - rb.t < RB.at[rb.n + 1] then return end
    if bound_ready(inst, comps) then
        inst.rb = nil
        S.rb_ok = S.rb_ok + 1
        log("mesh_rebind_ready", inst, "n=" .. rb.n, now)
        return
    end
    if rb.n >= 3 then rebind_giveup(inst, go, now, "not_ready"); return end
    rb.n = rb.n + 1
    S.rb_n = S.rb_n + 1
    log("mesh_rebind", inst, tostring(rb.n), now)
    if S.rb_probe < RB.probe_max then
        S.rb_probe = S.rb_probe + 1
        probe(inst, comps, "rebind " .. rb.n, now)
    end
    mr_clear(inst)
    if rebind_set(inst, comps, false) then rb.stage, rb.tw = "w", now
    else rebind_giveup(inst, go, now, "w_set") end
end

-- O's bind is due: BIND_DELAY after its holders were first created (clock oddities count as due).
local function bind_due(o, now)
    local t = S.t_created[o]
    return t == nil or now < t or now - t >= S.opts.bind_delay
end

-- Deferred swap, throttled by the caller (never for a taken instance): bind once BIND_DELAY has passed since O's
-- holders were created and O's preload is not pending (Ready, or off/unverified/failed/timeout: the delay alone).
local function mesh_pending_step(inst, go, now)
    inst.pm_poll = now
    local o = inst.pm
    if inst.shown ~= o then inst.pm = nil; preload_settle(o, now); return end
    local ps = preload_state(o, inst, now)
    if ps == "started" or not bind_due(o, now) then return end
    inst.pm = nil
    local r = do_mesh_swap(inst, go, o, now)
    if r == "swapped" and inst.mp == true then probe(inst, collect_meshes(go), "post O", now) end
    preload_settle(o, now)
end

local function apply_as_owned(inst, go, o, how, now)
    if inst.applies >= MAX_APPLIES then
        if not inst.capped then inst.capped = true; log("apply_cap", inst, how, now) end
        return
    end
    inst.applies = inst.applies + 1
    local holder, effect = component(go, T.holder), component(go, T.effect)
    if rtype(holder) ~= HOLDER_TYPE or rtype(effect) ~= EFFECT_TYPE then
        inst.no_fields = true                   -- not a standard rack layout: never retried
        log("apply_failed", inst, "components", now)
        return
    end
    local ok, why = rewrite_fields(holder, effect, inst.shown or inst.w, o)
    if not ok then
        -- holder/effect ids differ from the rack weapon (e.g. the Lim Cannon rack's inspect id): never retried
        if why == "field_mismatch" and inst.shown == nil then inst.no_fields = true end
        log("apply_failed", inst, why, now)
        return
    end
    inst.state = "as_owned"
    set_shown(inst, o)
    inst.pm = nil
    holder_acquired(inst, holder, now)
    inst.rb = nil
    if S.mesh == "armed" then
        local from = inst.mesh_base or inst.w
        if from == o then
            do_mesh_swap(inst, go, o, now)
        else
            early_create(o, now)                         -- holders now; the bind waits (BIND_DELAY + preload Ready)
            log_paths(inst, go, o, now)
            local ps = preload_state(o, inst, now)
            if ps == "started" or not bind_due(o, now) then
                mr_clear(inst)
                inst.pm, inst.pm_poll, inst.mesh = o, now, "deferred"   -- the current model stays until the bind
                S.deferred = S.deferred + 1
                log("mesh_deferred", inst, nil, now)
            else
                do_mesh_swap(inst, go, o, now)
                if ps == "ready" then preload_settle(o, now) end
            end
        end
    else
        inst.mesh = S.mesh
    end
    log("as_owned", inst, how, now)
    effect_refresh(inst, go, effect, o, now)
end

local function restore(inst, go, desired, why, now)
    if (inst.restores or 0) >= MAX_APPLIES then return end
    inst.restores = (inst.restores or 0) + 1
    mr_clear(inst)
    inst.rb = nil
    local po = inst.pm
    inst.pm = nil
    preload_settle(po, now)
    local holder, effect = component(go, T.holder), component(go, T.effect)
    local ok = rtype(holder) == HOLDER_TYPE and rtype(effect) == EFFECT_TYPE
        and rewrite_fields(holder, effect, inst.shown, inst.w) == true
    local m = mesh_restore(inst, go)
    if m == "restored" then inst.mesh_base = inst.w end
    if m ~= "none" then inst.mesh = m end
    if ok then
        if inst.hacq_orig ~= nil then              -- W's own _IsAcquired back
            local good = set_acquired(holder, inst.hacq_orig)
            inst.hacq_orig = nil
            log("holder_acquired", inst, good and "restored" or "restore_failed", now)
        end
        inst.state = desired
        set_shown(inst, nil)
        log("restored", inst, why, now)
    else
        inst.state = "restore_failed"            -- fields may still read O: the take path keeps treating it as O
        log("restore_failed", inst, why, now)
    end
end

-- Taken = hidden: the driver hides a rack whose _BooleanSwitcStatusHandle._IsOn reads true
-- (onUpdate/onStart). _IsGet alone is not taken: a rack respawned by level re-entry keeps
-- _IsGet true from its backup but is live and interactable. _IsOn unreadable -> the _IsGet
-- rule.
local function rack_taken(this)
    local on = bool(field(field(this, "_BooleanSwitcStatusHandle"), "_IsOn"))
    if on ~= nil then return on end
    return bool(field(field(this, "_StatusHandle"), "_IsGet")) == true
end

local function evaluate(inst, this, now)
    inst.t_eval = now
    if rack_taken(this) then
        if not inst.taken then inst.taken = true; set_block(inst, false, now) end
        return
    end
    inst.taken = false
    local go = D.go_of(this)
    if go == nil then return end
    if inst.shown ~= nil and S.fields == "armed" then
        -- rewrite lost (respawn at the same driver address / reset by the game): start over from W
        if u32(field(component(go, T.holder), "_WeaponID")) == inst.w then
            set_shown(inst, nil)
            mr_clear(inst)
            local po = inst.pm
            inst.pm = nil
            preload_settle(po, now)
            inst.hacq_orig = nil
            inst.state, inst.mesh_base, inst.orig, inst.mesh, inst.rf_o = "new", inst.w, nil, nil, nil
            inst.rb, inst.obind = nil, nil
            inst.off_orig = nil      -- stale Transforms: never touch them again
            log("rewrite_lost", inst, nil, now)
        end
    end
    local desired, o, how = desire(inst, now)
    if desired == "as_owned" then
        if inst.state ~= "as_owned" or inst.shown ~= o then
            if S.fields == "armed" and not inst.no_fields then
                apply_as_owned(inst, go, o, how, now)
            elseif inst.state ~= "take_only" then
                inst.state = "take_only"                -- display unchanged; the take path still rewrites W -> O
                log("take_only", inst, S.field_blocker or "no_fields", now)
            end
        end
    elseif desired ~= nil then
        if inst.shown ~= nil then
            restore(inst, go, desired, how, now)
        elseif inst.state ~= desired then
            inst.state = desired
            log(desired, inst, how, now)
        end
    end
    local blk = false
    if S.block == "armed" and inst.state == "as_owned" and inst.shown ~= nil and slotted(inst.shown, now) == true then
        local ok, mx = pcall(D.is_max, inst.shown)
        blk = not (ok and mx == false)          -- full or unreadable ammo of the displayed, slotted O
    end
    set_block(inst, blk, now)
end

local INSPECT_ORDER = { "wseq", "kind", "weapon_id", "rack_weapon_id", "shown_as", "position", "context_id",
                        "game_timestamp", "signal" }
local POS_ORDER = { "x", "y", "z" }

local function inspect_rate_ok(now)
    local oldest = S.insp_ts[S.insp_i]
    if oldest ~= nil and now >= oldest and (now - oldest) < 1.0 then return false end
    S.insp_ts[S.insp_i] = now
    S.insp_i = (S.insp_i % INSPECT_RATE) + 1
    return true
end

local function emit_inspect(inst, now, signal, force)
    if inst.inspected or inst.w == nil then return end
    if not force and not inspect_rate_ok(now) then return end
    inst.inspected = true
    if inst.ctx ~= nil then S.insp_ctx[inst.ctx] = true end
    local p = inst.pos
    local ev = { wseq = nil, kind = "rack_inspect", weapon_id = inst.w, rack_weapon_id = inst.w,
                 shown_as = inst.shown,
                 position = p and { x = p[1], y = p[2], z = p[3], __order = POS_ORDER } or nil,
                 context_id = inst.ctx, game_timestamp = math.floor(now * 1000), signal = signal,
                 __order = INSPECT_ORDER }
    local ok = pcall(D.emit, ev)
    if ok then S.emitted = S.emitted + 1 end
    log("inspect", inst, signal, now)
end

-- Inspect flag on the trigger arg (IsViewItemInfo first, else _IsInspectable); guarded by the
-- camera distance when a fresh camera sample exists (a flag on a far rack is counted in
-- insp_far, not emitted).
local IR2 = INSPECT_RANGE * INSPECT_RANGE
local function read_flags(trig)
    if trig == nil then return nil, nil end
    return bool(field(trig, "_IsInspectable")), (S.view and bool(field(trig, VIEW_FIELD)) or nil)
end

local function check_inspect(inst, trig, now)
    inst.t_insp = now
    if trig == nil then return end
    local a, v = read_flags(trig)
    if v ~= true and a ~= true then return end
    local cam, p = S.cam, inst.pos
    if cam ~= nil and p ~= nil and S.cam_ok_t ~= nil and now >= S.cam_ok_t and now - S.cam_ok_t <= CAM_MAX_AGE then
        local dx, dy, dz = p[1] - cam[1], p[2] - cam[2], p[3] - cam[3]
        if dx * dx + dy * dy + dz * dz > IR2 then
            S.insp_far = S.insp_far + 1
            return
        end
    end
    emit_inspect(inst, now, v == true and "view" or "inspectable")
end

local function evict()
    local victim, vt, any, at = nil, nil, nil, nil
    for k, inst in pairs(S.inst) do
        if inst.shown == nil and (vt == nil or inst.seen < vt) then victim, vt = k, inst.seen end
        if at == nil or inst.seen < at then any, at = k, inst.seen end
    end
    local k = victim or any
    if k ~= nil then
        if S.inst[k].block then S.any_block = math.max(0, S.any_block - 1) end
        mr_clear(S.inst[k])
        set_shown(S.inst[k], nil)
        S.inst[k] = nil
        S.n = S.n - 1
    end
end

local function new_instance(key, this, trig, now)
    if S.n >= INSTANCE_CAP then evict() end
    if S.n >= INSTANCE_CAP then return nil end
    local inst = { key = key, t_eval = -1e9, t_insp = -1e9, seen = now, state = "new", applies = 0 }
    S.inst[key] = inst
    S.n = S.n + 1
    inst.w = u32(field(field(this, "_Configure"), "_WeaponID"))
    if inst.w == nil or inst.w == 0 then inst.dead = true; return inst end
    inst.mesh_base = inst.w
    local go = D.go_of(this)
    if go == nil then inst.dead = true; return inst end
    local pok, p = pcall(D.position, go)
    if pok and type(p) == "table" then inst.pos = p end
    inst.ctx = read_ctx(go)
    if inst.ctx ~= nil and S.insp_ctx[inst.ctx] then inst.inspected = true end
    inst.unit = read_unit(go)
    inst.icon_y = trig and read_icon_y(trig) or 1.0
    return inst
end

local function drop(key)
    local inst = S.inst[key]
    if inst == nil then return end
    if inst.block then S.any_block = math.max(0, S.any_block - 1) end
    mr_clear(inst)
    set_shown(inst, nil)
    S.inst[key] = nil
    S.n = S.n - 1
end

-- Still the rack this record describes? (a driver address can be reused by another rack after an area unload):
-- same Configure weapon; at an evaluation also the same root position (<= 0.5 m).
local function same_rack(inst, this, full)
    if u32(field(field(this, "_Configure"), "_WeaponID")) ~= inst.w then return false end
    if not full or inst.pos == nil then return true end
    local pok, p = pcall(D.position, D.go_of(this))
    if not pok or type(p) ~= "table" then return true end
    local q = inst.pos
    local dx, dy, dz = p[1] - q[1], p[2] - q[2], p[3] - q[3]
    return dx * dx + dy * dy + dz * dz <= 0.25
end

on_pre = function(args)
    if args == nil then return end
    local key = to_key(args[2])
    if key == nil then return end
    local now = clock()
    local inst = S.inst[key]
    if (S.pending_n > 0 or inst == nil or inst.shown ~= nil or not (inst.inspected or inst.dead or inst.taken))
            and (S.cam_t == nil or now < S.cam_t or now - S.cam_t >= CAM_PERIOD) then
        sample_camera(now)
    end
    local this = nil
    if inst ~= nil then
        inst.seen = now
        -- as-owned: keep reading the inspect/view flags (panel focus), throttled
        if inst.shown ~= nil and S.inspect == "armed"
                and (inst.t_flag == nil or now < inst.t_flag or now - inst.t_flag >= INSPECT_PERIOD) then
            inst.t_flag = now
            local a, v = read_flags(read_trigger(args))
            inst.flag_on = (a == true or v == true)
        end
        if not inst.dead then
            local due_eval = now < inst.t_eval or now - inst.t_eval >= EVAL_PERIOD
            local due_insp = S.inspect == "armed" and not inst.inspected and not inst.taken
                and (now < inst.t_insp or now - inst.t_insp >= INSPECT_PERIOD)
            local due_mr = inst.mr_t0 ~= nil and (now < inst.mr_poll or now - inst.mr_poll >= MR_PERIOD)
            local due_pm = inst.pm ~= nil and not inst.taken and (now < inst.pm_poll or now - inst.pm_poll >= PM_PERIOD)
            local due_rb = inst.rb ~= nil and not inst.taken and (now < inst.rb.poll or now - inst.rb.poll >= MR_PERIOD)
            if due_eval or due_insp or due_mr or due_pm or due_rb then
                this = to_obj(args[2])
                if rtype(this) ~= RACK_TYPE then
                    inst.dead = true
                    set_block(inst, false, now)          -- clears any_block; this PRE stashes nothing at its end
                elseif not same_rack(inst, this, due_eval) then
                    log("instance_reset", inst, nil, now)
                    drop(key)
                    inst = nil                           -- re-created below from the rack now at this address
                else
                    if due_eval then evaluate(inst, this, now) end
                    if due_insp and not inst.taken then check_inspect(inst, read_trigger(args), now) end
                    if due_pm and inst.pm ~= nil and not inst.taken and inst.pm_poll ~= now then
                        local go = inst.shown ~= nil and D.go_of(this) or nil
                        if go ~= nil then mesh_pending_step(inst, go, now) end
                    end
                    if due_mr and inst.mr_t0 ~= nil and inst.mr_poll ~= now then
                        local go = (inst.shown ~= nil and not inst.taken) and D.go_of(this) or nil
                        if go ~= nil then mesh_refresh(inst, go, now) else mr_clear(inst) end
                    end
                    if due_rb and inst.rb ~= nil and not inst.taken and inst.rb.poll ~= now
                       and not rack_taken(this) then
                        local go = inst.shown ~= nil and D.go_of(this) or nil
                        if go ~= nil then rebind_step(inst, go, now) else inst.rb = nil end
                    end
                end
            end
        end
    end
    if inst == nil then
        this = this or to_obj(args[2])
        if rtype(this) ~= RACK_TYPE then return end
        local trig = read_trigger(args)
        inst = new_instance(key, this, trig, now)
        if inst == nil or inst.dead then return end
        evaluate(inst, this, now)
        if S.inspect == "armed" and not inst.inspected and not inst.taken then check_inspect(inst, trig, now) end
    end
    if inst.block then
        local st = storage()
        if st ~= nil then st.rd_block = true end
    end
end

-- The as-owned instance of W the panel belongs to: its inspect/view flag read true <= FLAG_MAX_AGE ago and nearest to a
-- fresh camera sample within INSPECT_RANGE (nil = none).
local function focus(w, now)
    local cam = S.cam
    if cam == nil or S.cam_ok_t == nil or now < S.cam_ok_t or now - S.cam_ok_t > CAM_MAX_AGE then return nil end
    local best, bd = nil, IR2
    for _, inst in pairs(S.inst) do
        local p = inst.pos
        if inst.w == w and inst.shown ~= nil and inst.state == "as_owned" and not inst.taken and p ~= nil
                and inst.flag_on == true and inst.t_flag ~= nil and now >= inst.t_flag
                and now - inst.t_flag <= FLAG_MAX_AGE then
            local dx, dy, dz = p[1] - cam[1], p[2] - cam[2], p[3] - cam[3]
            local d = dx * dx + dy * dy + dz * dz
            if d <= bd then best, bd = inst, d end
        end
    end
    return best
end

-- The System.Guid argument of setItemInfo (args[4]; a 16-byte struct is passed by pointer to
-- a copy under the MSVC x64 ABI), as the canonical lowercase string read_ctx produces; nil =
-- unreadable / zero / implausible.
local function read_guid(p)
    if p == nil or type(D.sdk.to_valuetype) ~= "function" then return nil end
    local k = to_key(p)
    -- a wrong ABI guess must not reach to_valuetype (an unguarded copy from a wild address is not pcall-catchable):
    -- user-mode range + 4-byte alignment (System.Guid alignment) or unreadable
    if k == nil or k < GUID_MIN_PTR or k > GUID_MAX_PTR or k % 4 ~= 0 then return nil end
    if S.guid_raw == nil then S.guid_raw = string.format("0x%x", k) end
    local ok, vt = pcall(D.sdk.to_valuetype, p, "System.Guid")
    if not ok or vt == nil then return nil end
    local s = reflect.guid_string(vt)
    if type(s) ~= "string" then return nil end
    s = string.lower(s)
    if s == ZERO_GUID or not string.find(s, GUID_PATTERN) then return nil end
    return s
end

-- The as-owned (untaken) instance of W whose rack ContextID equals the panel's Guid (most recently seen wins).
local function guid_inst(g, w)
    local best = nil
    for _, inst in pairs(S.inst) do
        if inst.ctx == g and inst.w == w and inst.shown ~= nil and inst.state == "as_owned" and not inst.taken
                and (best == nil or inst.seen > best.seen) then
            best = inst
        end
    end
    return best
end

-- An as-owned (untaken) instance of W without a readable ContextID: guid mode cannot place its panel -> old guard.
local function ctxless(w)
    for _, inst in pairs(S.inst) do
        if inst.ctx == nil and inst.w == w and inst.shown ~= nil and inst.state == "as_owned" and not inst.taken then
            return true
        end
    end
    return false
end

local function set_link(mode, inst, now)
    S.link = mode
    if S.link_logged ~= mode then
        S.link_logged = mode
        log("panel_link", inst, mode, now)
    end
end

-- setItemInfo PRE body: the panel arg carries W (_WeaponInfo._ID) and a focused rack instance shows O -> rewrite the
-- arg's WeaponItemInfo to O with O's fresh bullets (verified, read back; failure restores W) and, when verified, the
-- inline _ItemQuantityInfo._ID (value type: copy, write, store back, read back). If the driver later passes this
-- same object to pickDropItem, that take carries O -> the observer's as_owned_native path (vanilla take + mod consume).
panel_pre = function(args)
    if args == nil or rawget(_G, AP_GRANT_FLAG_KEY) ~= nil then return end     -- never during our own grant calls
    local info = to_obj(args[3])
    local wi = field(info, "_WeaponInfo")
    local w = u32(field(wi, "_ID"))
    if w == nil or S.shown_w[w] == nil then return end                       -- cheap filter first
    if rtype(info) ~= ACQ_TYPE or rtype(wi) ~= WI_TYPE then return end
    local now = clock()
    local g = read_guid(args[4])
    if not S.guid_logged then
        S.guid_logged = true
        log("panel_guid_read", nil, g or "unreadable", now)
    end
    local inst = nil
    if g ~= nil then
        inst = guid_inst(g, w)
        if inst ~= nil then
            S.g_match = S.g_match + 1
            set_link("guid", inst, now)
        elseif S.link == "guid" and not ctxless(w) then   -- link confirmed: a panel of no rack of ours is left alone
            S.g_nomatch = S.g_nomatch + 1
            return
        end
    elseif S.link ~= "guid" then
        set_link("unreadable", nil, now)
    end
    if inst == nil then                              -- fallback: live view flag + nearest within range
        inst = focus(w, now)
        if inst == nil then S.panel_skip = S.panel_skip + 1; return end
        S.g_fallback = S.g_fallback + 1
        if S.link ~= "guid" and S.link ~= "unreadable" then set_link("fallback", inst, now) end
    end
    local own_ok, own = pcall(D.owned, { w })                                -- W still unowned right now (fresh read)
    if not own_ok or type(own) ~= "table" or own[w] ~= false then S.panel_skip = S.panel_skip + 1; return end
    local o = inst.shown
    local okb, b = pcall(D.bullets, o)
    if not okb or type(b) ~= "number" or b ~= math.floor(b) or b <= 0 then S.panel_skip = S.panel_skip + 1; return end
    local b_in = field(wi, "_RemainingBulletNum")
    if not (wset(wi, "_RemainingBulletNum", b) and wset(wi, "_ID", o))
            or u32(field(wi, "_ID")) ~= o or field(wi, "_RemainingBulletNum") ~= b then
        wset(wi, "_ID", w)
        if b_in ~= nil then wset(wi, "_RemainingBulletNum", b_in) end
        log("panel_failed", inst, "rewrite_unverified", now)
        return
    end
    local q = "off"
    if S.qty_ok then
        local qi = field(info, "_ItemQuantityInfo")
        q = "failed"
        if u32(field(qi, "_ID")) == w and wset(qi, "_ID", o) and wset(info, "_ItemQuantityInfo", qi)
                and u32(field(field(info, "_ItemQuantityInfo"), "_ID")) == o then q = "ok" end
    end
    S.panel_n = S.panel_n + 1
    if inst.panel_q ~= q then inst.panel_q = q; log("panel", inst, "qty_" .. q, now) end
end

-- ---------------------------------------------------------------------------
-- Calls from weapon_pickup_observer hooks (rack take PRE/POST, inventory hooks)
-- ---------------------------------------------------------------------------
-- O currently written into this instance (nil = W / vanilla display).
function M.shown_for(key)
    local inst = key and S.inst[key]
    if inst == nil then return nil end
    return inst.shown
end

-- Take PRE of an untaken rack: the take-time inspect fallback (you cannot take without looking at it).
function M.on_take(key, w, pos, is_get_before)
    if D == nil or S.faulted or S.state == "off" or is_get_before ~= false or key == nil then return end
    local now = clock()
    local inst = S.inst[key]
    if inst == nil then
        if S.n >= INSTANCE_CAP then evict() end
        if S.n >= INSTANCE_CAP then return end
        inst = { key = key, w = u32(w), t_eval = -1e9, t_insp = -1e9, seen = now, state = "new", applies = 0,
                 pos = type(pos) == "table" and pos or nil }
        inst.mesh_base = inst.w
        S.inst[key] = inst
        S.n = S.n + 1
    end
    if inst.w ~= nil and inst.w ~= 0 then emit_inspect(inst, now, "take", true) end
end

-- Take POST with the rack hidden (_IsOn true; _IsGet true when _IsOn is unreadable): no marker, no block.
function M.note_taken(key)
    local inst = key and S.inst[key]
    if inst == nil then return end
    inst.taken = true
    set_block(inst, false, clock())
end

-- The observer's per-poll training-sim state (true | false | nil; plain data, no game call). true hides markers.
function M.note_sim(v)
    S.mk_sim = v == true
end

-- The observer's per-poll marker view (weapon_pickup_observer.marker_view_of; plain data, no
-- game call). When it is settled, every instance seen since the previous view is (re)bound
-- to it: inst.scn = its scene set, inst.bsim = seen inside a sim (never drawn). An instance
-- last seen in another scene keeps that binding, so it is not drawn here.
function M.note_view(v)
    if type(v) ~= "table" then return end
    local now = clock()
    local since = S.mview_t
    S.mview, S.mview_t = v, now
    if v.settled ~= true then return end
    for _, inst in pairs(S.inst) do
        if since == nil or since > now or inst.seen >= since then
            inst.scn, inst.bsim, inst.bound = v.scenes, v.sim == true, true
        end
    end
end

-- Inventory changed (pickDropItem / acquireWeaponItem seen): the next evaluation re-reads ownership.
function M.invalidate_ownership()
    S.own_t = nil
end

-- ---------------------------------------------------------------------------
-- Marker overlay (re.on_frame): drawing only
-- ---------------------------------------------------------------------------
local EMPTY = {}

local function read_markers()
    local open = _env.open or io.open
    local ok, f = pcall(open, MARKER_PATH, "r")
    if not ok or not f then
        S.pending, S.pending_n, S.mk_state = EMPTY, 0, "missing"
        return
    end
    local rok, data = pcall(function() local d = f:read(MARKER_MAX_READ + 1); f:close(); return d end)
    local set, n = nil, 0
    if rok then set, n = M.parse_markers(data) end
    if set == nil then
        S.pending, S.pending_n, S.mk_state = EMPTY, 0, "bad"
        return
    end
    S.pending, S.pending_n, S.mk_state = set, n, "ok"
end

local R2 = MARKER_RANGE * MARKER_RANGE

-- May this instance draw under view v? No view yet (never noted: distance + TTL only) = yes.
-- Otherwise it must be bound outside a sim, and its bound scene set must meet the current one
-- (either side unknown: distance only).
local function view_ok(inst, v)
    if v == nil then return true end
    if not inst.bound or inst.bsim then return false end
    local cur, b = v.scenes, inst.scn
    if cur == nil or b == nil then return true end
    for h in pairs(b) do
        if cur[h] then return true end
    end
    return false
end

local function frame_body()
    local now = clock()
    if S.mk_t == nil or now < S.mk_t or now - S.mk_t >= MARKER_PERIOD then
        S.mk_t = now
        read_markers()
    end
    S.scene_hidden = 0
    if S.pending_n == 0 then S.drawn = 0; return end
    -- Sim racks are no AP locations: no marker while the observer's sim state reads true
    -- (S.mk_sim: plain Lua state pushed by M.note_sim from the entry's per-poll note_snapshot;
    -- unknown / false = markers)
    if S.mk_sim then S.drawn = 0; return end
    -- no marker without a fresh view or while a menu / pause / transition is on (view per poll, M.note_view)
    local v = S.mview
    if v ~= nil then
        local vt = S.mview_t
        if vt == nil or now < vt or now - vt > VIEW_MAX_AGE then S.drawn, S.mk_hidden = 0, "stale"; return end
        if v.busy == true then S.drawn, S.mk_hidden = 0, "busy"; return end
    end
    S.mk_hidden = nil
    local cam = S.cam
    if cam == nil or S.cam_ok_t == nil or now < S.cam_ok_t or now - S.cam_ok_t > CAM_MAX_AGE then return end
    if _icon == nil or draw == nil or type(draw.world_to_screen) ~= "function" or Vector3f == nil then return end
    local n = 0
    for _, inst in pairs(S.inst) do
        local p = inst.pos
        if p ~= nil and not inst.dead and not inst.taken and S.pending[inst.w]
                and now >= inst.seen and now - inst.seen <= INSTANCE_TTL then
            if not view_ok(inst, v) then
                S.scene_hidden = S.scene_hidden + 1          -- seen in another scene / inside a sim / not bound yet
            else
                local dx, dy, dz = p[1] - cam[1], p[2] - cam[2], p[3] - cam[3]
                if dx * dx + dy * dy + dz * dz <= R2 then
                    local w3 = inst.v3
                    if w3 == nil then
                        w3 = Vector3f.new(p[1], p[2] + (inst.icon_y or 1.0) + MARKER_LIFT, p[3])
                        inst.v3 = w3
                    end
                    local s = draw.world_to_screen(w3)
                    if s ~= nil then
                        _icon(s.x - ICON_HALF, s.y - ICON_HALF)
                        n = n + 1
                    end
                end
            end
        end
    end
    S.drawn = n
end

function M.frame()
    if S.state ~= "armed" or S.faulted then return end
    local ok = pcall(frame_body)
    if not ok then S.frame_errors = S.frame_errors + 1 end
end

-- Entry (flag on only): registers the drawing callback once. The icon is ap_notify_overlay.draw_icon (procedural,
-- draw.filled_circle only); requiring that module has no side effect.
function M.install_overlay()
    if _overlay then return false end
    _overlay = true
    local ok, ov = pcall(require, "pragmata_ap.ap_notify_overlay")
    if ok and type(ov) == "table" and type(ov.draw_icon) == "function" then _icon = ov.draw_icon end
    if re ~= nil and type(re.on_frame) == "function" then re.on_frame(function() M.frame() end) end
    return true
end

-- ---------------------------------------------------------------------------
-- Block (weapon_pickups.rack_suppress.display; tolerated, unparsed by the bridge)
-- ---------------------------------------------------------------------------
local BLOCK_ORDER = { "enabled", "state", "blocker", "hook", "fields", "field_blocker", "mesh", "mesh_blocker",
                      "mesh_ready", "mesh_ready_blocker", "preload", "preload_blocker", "preload_try", "preloads",
                      "holder_acquired", "holder_acquired_blocker", "holder_acquired_ok", "holder_acquired_failed",
                      "mesh_reenable", "mesh_reenable_blocker", "mesh_reenables_ok", "mesh_reenables_failed",
                      "mesh_refreshes", "mesh_not_ready", "mesh_refresh_failed",
                      "mesh_rebind", "mesh_rebinds", "mesh_rebind_ready", "mesh_giveups",
                      "effect_refresh", "effect_refresh_blocker", "effect_refreshes", "effect_refresh_failed",
                      "block_full", "inspect", "view_flag", "panel", "panel_blocker", "panel_rewrites", "panel_skipped",
                      "panel_link", "panel_guid_raw", "panel_guid_match", "panel_guid_nomatch", "panel_fallback",
                      "instances", "as_owned", "blocked", "inspected",
                      "inspect_far", "markers", "last_error", "log", "dropped" }
local PL_ORDER = { "started", "ready", "timeout", "failed", "released", "deferred" }

-- View diagnostics: "none" (no view noted) | "ok" | "stale" (older than VIEW_MAX_AGE).
local function view_state()
    if S.mview == nil or S.mview_t == nil then return "none" end
    local now = clock()
    if now < S.mview_t or now - S.mview_t > VIEW_MAX_AGE then return "stale" end
    return "ok"
end
local MK_ORDER = { "file", "pending", "drawn", "sim_hidden", "frame_errors", "view", "hidden", "scene_hidden" }

function M.block()
    local as_owned, insp = 0, 0
    for _, inst in pairs(S.inst) do
        if inst.shown ~= nil then as_owned = as_owned + 1 end
        if inst.inspected then insp = insp + 1 end
    end
    local lg = {}
    for i = 1, S.log_n do lg[i] = S.log[i] end
    return {
        enabled = true, state = S.state, blocker = S.blocker, hook = S.hook, fields = S.fields,
        field_blocker = S.field_blocker, mesh = S.mesh, mesh_blocker = S.mesh_blocker, block_full = S.block,
        inspect = S.inspect, view_flag = S.view, panel = S.panel, panel_blocker = S.panel_blocker,
        effect_refresh = S.refresh, effect_refresh_blocker = S.refresh_blocker, effect_refreshes = S.rf_ok,
        effect_refresh_failed = S.rf_fail,
        mesh_ready = S.mr_ok and "armed" or (S.mr_blocker and "unverified" or "off"), mesh_ready_blocker = S.mr_blocker,
        preload = S.preload, preload_blocker = S.preload_blocker,
        preload_try = (#S.pf_tries > 0) and table.concat(S.pf_tries, " | ") or nil,
        holder_acquired = S.holder_acq, holder_acquired_blocker = S.holder_acq_blocker,
        holder_acquired_ok = S.ha_ok, holder_acquired_failed = S.ha_fail,
        mesh_reenable = S.me, mesh_reenable_blocker = S.me_blocker, mesh_reenables_ok = S.me_ok,
        mesh_reenables_failed = S.me_fail,
        preloads = { started = S.pl_n.started, ready = S.pl_n.ready, timeout = S.pl_n.timeout, failed = S.pl_n.failed,
                     released = S.pl_n.released, deferred = S.deferred, __order = PL_ORDER },
        mesh_refreshes = S.mr_refresh, mesh_not_ready = S.mr_timeout, mesh_refresh_failed = S.mr_fail,
        mesh_rebind = (S.opts.rebind and S.mr_ok) and "armed" or "off", mesh_rebinds = S.rb_n,
        mesh_rebind_ready = S.rb_ok, mesh_giveups = S.rb_giveup,
        panel_link = S.link, panel_guid_raw = S.guid_raw, panel_guid_match = S.g_match,
        panel_guid_nomatch = S.g_nomatch, panel_fallback = S.g_fallback,
        panel_rewrites = S.panel_n, panel_skipped = S.panel_skip, instances = S.n, as_owned = as_owned,
        blocked = S.any_block,
        inspected = insp, inspect_far = S.insp_far,
        markers = { file = S.mk_state, pending = S.pending_n, drawn = S.drawn, sim_hidden = S.mk_sim == true,
                    frame_errors = S.frame_errors, view = view_state(), hidden = S.mk_hidden,
                    scene_hidden = S.scene_hidden, __order = MK_ORDER },
        last_error = S.last_error, log = lg, dropped = S.log_dropped, __order = BLOCK_ORDER,
    }
end

M._internals = { CATEGORY = CATEGORY, ORDER = ORDER, O_PATHS = O_PATHS, MARKER_PATH = MARKER_PATH,
                 MARKER_RANGE = MARKER_RANGE, INSTANCE_CAP = INSTANCE_CAP, MAX_APPLIES = MAX_APPLIES }

return M
