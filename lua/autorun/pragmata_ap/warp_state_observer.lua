-- pragmata_ap.warp_state_observer: read-only diagnostic for the observer's warp_state section. It samples the fade,
-- pause, checkpoint and GUI-mutex state around a warp, plus player-control probes, into a compact digest and a
-- bounded change ring.
-- Called by observer.lua (M.sample per frame, throttled to SAMPLE_INTERVAL; M.read at 2 Hz) only while its warp_state
-- switch is on (default off). Loading performs no SDK call, IO, hook or callback. Output schema:
-- "pragmata.warp_state/1" (see observer.lua).
-- Safety: field reads only (REField:get_data), after each field's metadata (name, declaring owner, type, non-static)
-- is validated; no method call, setter or hook, and nothing writes game state. Anything absent or ambiguous is listed
-- in unresolved. Instances are re-acquired every sample and never retained; each manager is read under its own pcall.

local M = {}

M.SCHEMA = "pragmata.warp_state/1"
M.SAMPLE_INTERVAL = 0.05    -- seconds between real samples on the per-frame path (0 = every frame)
M.MAX_CONTROLLERS = 16
M.MAX_PAUSE_ENTRIES = 16
M.MAX_CHANGES = 256

local FADE_MGR = "app.FadeManager"
local FADE_CTL = "app.FadeController"
local FADE_ARR = "app.FadeController[]"
local FADE_SEL = "app.FadeTypeSelector"
local MUTEX = "app.MutexObject"
local PAUSE_MGR = "app.PauseManager"
local PINFO = "app.PauseManager.PauseInfo"
local PINFO_ARR = PINFO .. "[]"
local PLIST = "System.Collections.Generic.List`1<app.PauseManager.PauseInfo>"
local PILIST = "System.Collections.Generic.IList`1<app.PauseManager.PauseInfo>"
local RLIST = "System.Collections.Generic.List`1<app.PauseManager.RequestInfo>"
local RILIST = "System.Collections.Generic.IList`1<app.PauseManager.RequestInfo>"
local CP_MGR = "app.CheckPointManager"
local GUI_MGR = "app.GuiDataManager"
local U32, I32_MIN, I32_MAX = 4294967295, -2147483648, 2147483647
local SEQ_MAX = 9007199254740991
local MAX_SEL_FIELDS = 16
M.MAX_SETTERS = 16
local MAIN_MODE, IN_GAME = "app.MainModeManager", "app.InGameMode"
local CHR_MGR, PLAYER_HANDLE, PLAYER_UPD = "app.CharacterManager", "app.PlayerHandle", "app.PlayerUpdater"
local DIS_DRV, DIS_LAYER, DIS_SETTER = "app.PlayerDisablementDriver", "PlayerDisablementLayerController",
    "PlayerDisablementSetter"
local IN_DRV, CMD_UPD, CAM_CTL, LIMITER = "app.PlayerInputDriver", "app.PlayerCommandUpdater",
    "app.PlayerCameraController", "PlayerActionLimiterController"
local GLOBAL_SVC, OCC_MED = "app.GlobalService", "app.OccupyMediator"
local function glist(t) return "System.Collections.Generic.List`1<" .. t .. ">" end
local function gilist(t) return "System.Collections.Generic.IList`1<" .. t .. ">" end
local DIS_TYPES = { "System.UInt64", "app.player.DisablementStatus" }
local SETTER_ARRS = { DIS_SETTER .. "[]", DIS_SETTER .. "_Array1D" }

-- ---------------------------------------------------------------------------
-- Field specs: { key, owner, spellings, allowed declared types, kind }
-- kind: u32 | i32 | bool | num | set (non-null -> bool) | ref (container, not digested)
-- ---------------------------------------------------------------------------
local function prop(n) return { n, "<" .. n .. ">k__BackingField" } end

local CTL_SPECS = {
    { "phase", FADE_CTL, { "_Phase" }, { "app.FadeController.Phase", "app.FadeController+Phase" }, "i32" },
    { "owner", FADE_CTL, { "_RequestOwner" }, { "System.String" }, "set" },
    { "mutex", FADE_CTL, { "_Mutex" }, { MUTEX }, "set" },
    { "duration", FADE_CTL, { "_Duration" }, { "System.Single" }, "num" },
    { "delay", FADE_CTL, { "_Delay" }, { "System.Single" }, "num" },
    { "busy", FADE_CTL, prop("IsBusy"), { "System.Boolean" }, "bool" },
    { "fade_in", FADE_CTL, prop("IsFadeIn"), { "System.Boolean" }, "bool" },
    { "fade_out", FADE_CTL, prop("IsFadeOut"), { "System.Boolean" }, "bool" },
    { "completed", FADE_CTL, prop("IsCompleted"), { "System.Boolean" }, "bool" },
    { "completed_fade_in", FADE_CTL, prop("IsCompletedFadeIn"), { "System.Boolean" }, "bool" },
    { "completed_fade_out", FADE_CTL, prop("IsCompletedFadeOut"), { "System.Boolean" }, "bool" },
}
local CTL_SUFFIXES = { "present", "phase", "hash", "owner", "mutex", "duration", "delay", "busy",
    "fade_in", "fade_out", "completed", "completed_fade_in", "completed_fade_out" }
local PE_SUFFIXES = { "type", "owner", "count" }
local CP_SPECS = {
    { "last", CP_MGR, { "_LastAccessCheckPoint" }, { "System.UInt32" }, "u32" },
    { "use_local", CP_MGR, { "_UseStageLocalCheckPoint" }, { "System.Boolean" }, "bool" },
    { "local", CP_MGR, { "_CurrentLocalStageCheckPointHash" }, { "System.UInt32" }, "u32" },
    { "basement", CP_MGR, { "_CurrentBasementRespawnPointHash" }, { "System.UInt32" }, "u32" },
}

-- Pre-built digest key strings (no per-frame string concatenation).
local CK, PK = {}, {}
for i = 0, M.MAX_CONTROLLERS - 1 do
    CK[i] = {}
    for _, s in ipairs(CTL_SUFFIXES) do CK[i][s] = "fade." .. i .. "." .. s end
end
for i = 0, M.MAX_PAUSE_ENTRIES - 1 do
    PK[i] = {}
    for _, s in ipairs(PE_SUFFIXES) do PK[i][s] = "pause." .. i .. "." .. s end
end

local DK = {}
for i = 0, M.MAX_SETTERS - 1 do DK[i] = "player.dis.set." .. i end

-- ---------------------------------------------------------------------------
-- Helpers
-- ---------------------------------------------------------------------------
local util = require("pragmata_ap.util")
local name = util.type_name
local receiver = util.receiver
local function in_list_name(x, list)
    for _, y in ipairs(list) do if x == y then return true end end
    return false
end
local function ctl_receiver(o)
    local td = o:get_type_definition()
    if name(td) == FADE_CTL then return end
    if td.is_a ~= nil and td:is_a(FADE_CTL) == true then return end
    error("receiver mismatch: " .. FADE_CTL)
end
-- exact type name, or a subtype of it (is_a)
local function recv(o, t)
    if o == nil then error("absent receiver: " .. t) end
    local td = o:get_type_definition()
    if name(td) == t then return end
    if td.is_a ~= nil and td:is_a(t) == true then return end
    error("receiver mismatch: " .. t)
end
local function recv_any(o, list)
    if o == nil then error("absent receiver: " .. list[1]) end
    if in_list_name(name(o:get_type_definition()), list) then return end
    error("receiver mismatch: " .. list[1])
end
local function integer(v, lo, hi, what)
    if type(v) ~= "number" or v ~= v or v < lo or v > hi or v ~= math.floor(v) then
        error("invalid integer: " .. what)
    end
    return v
end
local function value(kind, v, what)
    if kind == "set" then return v ~= nil and v ~= "" end
    if kind == "bool" then
        if type(v) ~= "boolean" then error("invalid Boolean: " .. what) end
        return v
    end
    if kind == "num" then
        if type(v) ~= "number" or v ~= v or v == math.huge or v == -math.huge then
            error("invalid number: " .. what)
        end
        return v
    end
    if kind == "u32" then return integer(v, 0, U32, what) end
    if kind == "u64" then return integer(v, 0, SEQ_MAX, what) end
    if kind == "count" then return integer(v, 0, I32_MAX, what) end
    return integer(v, I32_MIN, I32_MAX, what)
end
local seq_or_nil = util.seq_or_nil
local function in_list(x, list)
    for _, y in ipairs(list) do if x == y then return true end end
    return false
end

-- Exact-metadata lookup under the allowed spellings; nil when absent/ambiguous/mismatched.
local function resolve(sdk, owner, spellings, types, static, first)
    local td = sdk.find_type_definition(owner)
    if td == nil or name(td) ~= owner then return nil end
    local found
    for _, s in ipairs(spellings) do
        local f = td:get_field(s)
        if f ~= nil then
            if first then found = f; break end            -- spellings listed by preference
            if found ~= nil then return nil end           -- ambiguous
            found = f
        end
    end
    if found == nil then return nil end
    if not in_list(found:get_name(), spellings) or name(found:get_declaring_type()) ~= owner
        or not in_list(name(found:get_type()), types) or found:is_static() ~= (static == true)
        or found:is_literal() ~= false then return nil end
    return found
end

-- The unique instance System.UInt32 field app.FadeTypeSelector declares (bounded walk).
local function selector_inner(sdk)
    local td = sdk.find_type_definition(FADE_SEL)
    if td == nil or name(td) ~= FADE_SEL then return nil end
    local fields = td:get_fields()
    if type(fields) ~= "table" and type(fields) ~= "userdata" then return nil end
    local selected
    for i, f in ipairs(fields) do
        if i > MAX_SEL_FIELDS then return nil end
        if name(f:get_declaring_type()) == FADE_SEL and name(f:get_type()) == "System.UInt32"
            and f:is_static() == false and f:is_literal() == false then
            if selected ~= nil then return nil end
            selected = f
        end
    end
    return selected
end

-- ---------------------------------------------------------------------------
-- State
-- ---------------------------------------------------------------------------
local _meta, _stats, _prev, _ring, _phase, _last_at, _unresolved, _hash_off, _sec_ok, _off
local function init()
    _stats = { samples = 0, frames = 0, errors = 0, changes_total = 0, last_error = nil, clock = nil }
    _prev = nil          -- digest of the last sample (key -> primitive)
    _ring = {}
    _phase = nil
    _last_at = nil
    _hash_off = false    -- sticky: a fade-type-hash read failed once -> stop trying
    _sec_ok = { fade = false, pause = false, cp = false, gui = false, player = false }
    _off = {}            -- sticky per-group read failures of the player probes
end
init()

function M.reset() _meta = nil; _unresolved = nil; init() end
function M.stats()
    return { samples = _stats.samples, frames = _stats.frames, errors = _stats.errors,
             changes_total = _stats.changes_total, last_error = _stats.last_error }
end

local function fail(err)
    _stats.errors = _stats.errors + 1
    _stats.last_error = string.sub(tostring(err), 1, 256)
end


-- Player-control probe descriptors (see header). Property spellings: backing field or `_Name`.
-- All spellings the SDK metadata can imply: plain, _Name, <Name>k__BackingField (first match wins).
local function bk(n) return { "<" .. n .. ">k__BackingField", "_" .. n, n } end
-- Player-control probes (the player sub-block, not part of known): after a scripted requestWarpStage the player can
-- look around but not move. Field reads along CharacterManager._CachedPlayerHandle -> PlayerHandle._Updater ->
-- PlayerUpdater (disablement layers, input inhibit, camera warp flags, action limiter), MainModeManager._InGameMode
-- and the GlobalService occupy mediator counts. Each group has its own pcall and a sticky off switch.
local function player_metadata(sdk, want)
    local P = {}
    local function w(key, owner, sp, ty, static)
        if #sp == 1 and string.sub(sp[1], 1, 1) == "_" then
            local n = string.sub(sp[1], 2)
            sp = { sp[1], "<" .. n .. ">k__BackingField", n }   -- try every implied spelling
        end
        return want(key, resolve(sdk, owner, sp, ty, static, #sp > 1))
    end
    local BOOL, I32, U32T = { "System.Boolean" }, { "System.Int32" }, { "System.UInt32" }
    -- InGameMode scalars (reached by field: MainModeManager._InGameMode)
    P.im = w("mode.in_game_mode", MAIN_MODE, { "_InGameMode" }, { IN_GAME })
    P.imf = {}
    for _, s in ipairs({
        { "mode.setup_req", "_SetupRequestCharacterCount", I32, "count", "mode.setup_req" },
        { "mode.setup_done", "_SetupCompleteCharacterCount", I32, "count", "mode.setup_done" },
        { "mode.playable", "_IsPlayableInGameMode", BOOL, "bool", "mode.playable" },
        { "mode.fall_warped", "_IsFallWarped", BOOL, "bool", "mode.fall_warped" },
        { "mode.restart_req", "_RequestRestartInGamePlay", BOOL, "bool", "mode.restart_req" },
    }) do
        local f = w(s[1], IN_GAME, { s[2] }, s[3])
        if f then P.imf[#P.imf + 1] = { s[5], f, s[4] } end
    end
    local pm = w("mode.play_mode", IN_GAME, bk("CurrentPlayMode"),
        { "PlayMode", "app.PlayMode", "app.InGameMode.PlayMode", "app.InGameMode+PlayMode" })
    if pm then P.imf[#P.imf + 1] = { "mode.play_mode", pm, "i32" } end
    -- CharacterManager: cached player handle + pending warp requests
    P.handle = w("player.handle", CHR_MGR, bk("CachedPlayerHandle"), { PLAYER_HANDLE })
    P.wreq = w("chr.warp_requests", CHR_MGR, bk("WarpRequestList"), { glist("WarpRequest"), gilist("WarpRequest") })
    if P.wreq then P.wreq_size = w("chr.warp_requests._size", glist("WarpRequest"), { "_size" }, I32) end
    P.upd = w("player.updater", PLAYER_HANDLE, bk("Updater"), { PLAYER_UPD })
    P.dis_drv = w("player.dis_driver", PLAYER_UPD, bk("PlayerDisablementDriver"), { DIS_DRV })
    P.in_drv = w("player.input_driver", PLAYER_UPD, bk("PlayerInputDriver"), { IN_DRV })
    P.cam = w("player.camera", PLAYER_UPD, bk("PlayerCamera"), { CAM_CTL })
    P.limiter = w("player.limiter", PLAYER_UPD, { "_ActionLimiterController" }, { LIMITER })
    P.mini_demo = w("player.mini_demo", PLAYER_UPD, { "_IsMiniDemoSkipping" }, BOOL)
    -- disablement layer
    P.dis_layer = w("player.dis_layer", DIS_DRV, { "_DisablementLayerController" }, { DIS_LAYER })
    P.dis_status = w("player.dis_status", DIS_LAYER, { "_DisablementStatus" }, DIS_TYPES)
    P.dis_prev = w("player.dis_prev", DIS_LAYER, { "_PrevDisablementStatus" }, DIS_TYPES)
    P.dis_setters = w("player.dis_setters", DIS_LAYER, { "_DisablementSetters" }, SETTER_ARRS)
    P.dis_set_status = w("player.dis_setter_status", DIS_SETTER, { "_DisablementStatus" }, DIS_TYPES)
    -- input driver / command updater
    P.cam_inhibit = w("player.cam_inhibit", IN_DRV, bk("InhibitCameraControl"), BOOL)
    P.cmd_upd = w("player.cmd_updater", IN_DRV, { "_CommandUpdater" }, { CMD_UPD })
    P.inhibit = w("player.inhibit_cmds", CMD_UPD, { "_InhibitCommands" },
                  { glist("System.UInt32"), gilist("System.UInt32") })
    if P.inhibit then P.inhibit_size = w("player.inhibit_cmds._size", glist("System.UInt32"), { "_size" }, I32) end
    -- camera / limiter
    P.cam_warp = w("player.cam_warp", CAM_CTL, { "_IsPlayerWarp" }, BOOL)
    P.cam_switch = w("player.cam_switch", CAM_CTL, { "_SwitchControlEnabled" }, BOOL)
    P.lim_active = w("player.limiter_active", LIMITER, { "_IsActive" }, BOOL)
    -- occupy mediator (static GlobalService member)
    P.occ = w("occupy.mediator", GLOBAL_SVC, { "_OccupyMediator" }, { OCC_MED }, true)
    P.occ_req = w("occupy.requests", OCC_MED, { "_OccupyRequests" },
                  { glist("OccupyRequest"), gilist("OccupyRequest") })
    if P.occ_req then P.occ_req_size = w("occupy.requests._size", glist("OccupyRequest"), { "_size" }, I32) end
    P.occ_unlock = w("occupy.unlock", OCC_MED, { "_OccupyUnlockRequestEntries" },
        { glist("app.OccupyHandle"), gilist("app.OccupyHandle") })
    if P.occ_unlock then P.occ_unlock_size = w("occupy.unlock._size", glist("app.OccupyHandle"), { "_size" }, I32) end
    local DICT = "System.Collections.Generic.Dictionary`2<app.ContextID,System.Object>"
    P.occ_managed = w("occupy.managed", OCC_MED, { "_ManagedOccupyInfo" },
        { DICT, "System.Collections.Generic.IDictionary`2<app.ContextID,System.Object>" })
    if P.occ_managed then P.occ_managed_count = w("occupy.managed._count", DICT, { "_count" }, I32) end
    return P
end

-- Resolve every descriptor once. Unresolved keys are collected (sorted) in _unresolved.
local function metadata(sdk)
    if _meta ~= nil then return _meta end
    local D, un = { ctl = {}, cp = {} }, {}
    local function want(key, f) if f == nil then un[#un + 1] = key end return f end
    D.controllers = want("fade.controllers", resolve(sdk, FADE_MGR, { "_FadeControllers" }, { FADE_ARR }))
    for _, s in ipairs(CTL_SPECS) do
        local f = want("fade." .. s[1], resolve(sdk, s[2], s[3], s[4]))
        if f then D.ctl[#D.ctl + 1] = { s[1], f, s[5] } end
    end
    D.sel = resolve(sdk, FADE_CTL, { "_FadeTypeHash" }, { FADE_SEL })
    D.sel_inner = D.sel and selector_inner(sdk) or nil
    if D.sel_inner == nil then un[#un + 1] = "fade.hash" end
    D.ptypes = want("pause.types", resolve(sdk, PAUSE_MGR, { "_CurrentPauseTypes" }, { "System.UInt32" }))
    D.ptags = want("pause.tags", resolve(sdk, PAUSE_MGR, { "_CurrentPauseSystemTags" }, { "System.UInt32" }))
    D.plist = want("pause.list", resolve(sdk, PAUSE_MGR, { "_CurrentPauseList" }, { PLIST, PILIST }))
    if D.plist then
        D.psize = want("pause.list._size", resolve(sdk, PLIST, { "_size" }, { "System.Int32" }))
        D.pitems = want("pause.list._items", resolve(sdk, PLIST, { "_items" }, { PINFO_ARR }))
        D.pe_type = want("pause.entry.type", resolve(sdk, PINFO, { "_PauseType" },
            { "app.PauseManager.PauseType", "app.PauseManager+PauseType" }))
        D.pe_owner = want("pause.entry.owner", resolve(sdk, PINFO, { "_OwnerNameHash" }, { "System.UInt32" }))
        D.pe_count = want("pause.entry.count", resolve(sdk, PINFO, { "_PauseCallCount" }, { "System.Int32" }))
    end
    D.preq = want("pause.requests", resolve(sdk, PAUSE_MGR, { "_PauseRequests" }, { RLIST, RILIST }))
    if D.preq then
        D.rsize = want("pause.requests._size", resolve(sdk, RLIST, { "_size" }, { "System.Int32" }))
    end
    for _, s in ipairs(CP_SPECS) do
        local f = want("cp." .. s[1], resolve(sdk, s[2], s[3], s[4]))
        if f then D.cp[#D.cp + 1] = { "cp." .. s[1], f, s[5] } end
    end
    D.gmutex = want("gui.mutex", resolve(sdk, GUI_MGR, { "_MutexObject" }, { MUTEX }))
    D.pl = player_metadata(sdk, want)
    table.sort(un)
    _meta, _unresolved = D, un
    return D
end

-- ---------------------------------------------------------------------------
-- Section samplers: each writes its keys into `dg` and records them in `wk`.
-- ---------------------------------------------------------------------------
local function put(dg, wk, k, v) dg[k] = v; wk[#wk + 1] = k end

local function read_hash(D, c)
    local sel = D.sel:get_data(c)
    if sel == nil then return nil end
    receiver(sel, FADE_SEL)
    return value("u32", D.sel_inner:get_data(sel), "fade.hash")
end

local function sample_fade(sdk, D, dg, wk)
    local mgr = sdk.get_managed_singleton(FADE_MGR)
    receiver(mgr, FADE_MGR)
    if D.controllers == nil then return end
    local arr = D.controllers:get_data(mgr)
    local n = 0
    if arr ~= nil then
        receiver(arr, FADE_ARR)
        n = integer(arr:get_size(), 0, I32_MAX, "fade.n")
    end
    put(dg, wk, "fade.n", n)
    for i = 0, math.min(n, M.MAX_CONTROLLERS) - 1 do
        local K = CK[i]
        local c = arr:get_element(i)
        if c == nil then
            put(dg, wk, K.present, false)
        else
            ctl_receiver(c)
            put(dg, wk, K.present, true)
            for _, s in ipairs(D.ctl) do put(dg, wk, K[s[1]], value(s[3], s[2]:get_data(c), K[s[1]])) end
            if D.sel_inner ~= nil and not _hash_off then
                local ok, h = pcall(read_hash, D, c)
                if ok then
                    put(dg, wk, K.hash, h)
                else
                    _hash_off = true
                    fail("fade.hash: " .. tostring(h))
                    _unresolved[#_unresolved + 1] = "fade.hash_read"
                    table.sort(_unresolved)
                end
            end
        end
    end
end

local function list_size(sizef, list, t)
    receiver(list, t)
    return integer(sizef:get_data(list), 0, I32_MAX, "list._size")
end

local function sample_pause(sdk, D, dg, wk)
    local mgr = sdk.get_managed_singleton(PAUSE_MGR)
    receiver(mgr, PAUSE_MGR)
    if D.ptypes then put(dg, wk, "pause.types", value("u32", D.ptypes:get_data(mgr), "pause.types")) end
    if D.ptags then put(dg, wk, "pause.tags", value("u32", D.ptags:get_data(mgr), "pause.tags")) end
    if D.plist and D.psize then
        local list = D.plist:get_data(mgr)
        local n = 0
        if list ~= nil then n = list_size(D.psize, list, PLIST) end
        put(dg, wk, "pause.n", n)
        local m = math.min(n, M.MAX_PAUSE_ENTRIES)
        if m > 0 and D.pitems then
            local items = D.pitems:get_data(list)
            receiver(items, PINFO_ARR)
            if integer(items:get_size(), 0, I32_MAX, "pause.items") < n then error("pause list capacity mismatch") end
            for i = 0, m - 1 do
                local e, K = items:get_element(i), PK[i]
                receiver(e, PINFO)
                if D.pe_type then put(dg, wk, K.type, value("i32", D.pe_type:get_data(e), K.type)) end
                if D.pe_owner then put(dg, wk, K.owner, value("u32", D.pe_owner:get_data(e), K.owner)) end
                if D.pe_count then put(dg, wk, K.count, value("i32", D.pe_count:get_data(e), K.count)) end
            end
        end
    end
    if D.preq and D.rsize then
        local list = D.preq:get_data(mgr)
        put(dg, wk, "pause.req", list ~= nil and list_size(D.rsize, list, RLIST) or 0)
    end
end

local function sample_cp(sdk, D, dg, wk)
    local mgr = sdk.get_managed_singleton(CP_MGR)
    receiver(mgr, CP_MGR)
    for _, s in ipairs(D.cp) do put(dg, wk, s[1], value(s[3], s[2]:get_data(mgr), s[1])) end
end

local function sample_gui(sdk, D, dg, wk)
    local mgr = sdk.get_managed_singleton(GUI_MGR)
    receiver(mgr, GUI_MGR)
    if D.gmutex then put(dg, wk, "gui.mutex", D.gmutex:get_data(mgr) ~= nil) end
end


-- ---------------------------------------------------------------------------
-- Player-control probes. Returns false (never an error) when the player is simply not there.
-- ---------------------------------------------------------------------------
-- Run one group under its own pcall; a failure switches the group off for good (one error).
local function group(g, fn, ...)
    if _off[g] then return end
    local ok, err = pcall(fn, ...)
    if ok then return end
    _off[g] = true
    fail(g .. ": " .. tostring(err))
    _unresolved[#_unresolved + 1] = g .. "_read"
    table.sort(_unresolved)
end

local function sample_mode(sdk, P, dg, wk)
    if P.im == nil then return end
    local mm = sdk.get_managed_singleton(MAIN_MODE)
    if mm == nil then return end
    recv(mm, MAIN_MODE)
    local im = P.im:get_data(mm)
    if im == nil then return end
    recv(im, IN_GAME)
    for _, s in ipairs(P.imf) do put(dg, wk, s[1], value(s[3], s[2]:get_data(im), s[1])) end
end

local function list_count(sizef, lst, t, what)
    recv(lst, t)
    return integer(sizef:get_data(lst), 0, I32_MAX, what)
end

local function sample_dis(P, upd, dg, wk)
    if P.dis_drv == nil then return end
    local drv = P.dis_drv:get_data(upd)
    if drv == nil or P.dis_layer == nil then return end
    recv(drv, DIS_DRV)
    local lc = P.dis_layer:get_data(drv)
    if lc == nil then return end
    recv(lc, DIS_LAYER)
    if P.dis_status then
        put(dg, wk, "player.dis.status", value("u64", P.dis_status:get_data(lc), "player.dis.status"))
    end
    if P.dis_prev then put(dg, wk, "player.dis.prev", value("u64", P.dis_prev:get_data(lc), "player.dis.prev")) end
    if P.dis_setters and P.dis_set_status then
        local arr = P.dis_setters:get_data(lc)
        if arr ~= nil then
            recv_any(arr, SETTER_ARRS)
            local n = integer(arr:get_size(), 0, I32_MAX, "player.dis.n")
            put(dg, wk, "player.dis.n", n)
            for i = 0, math.min(n, M.MAX_SETTERS) - 1 do
                local e = arr:get_element(i)
                recv(e, DIS_SETTER)
                put(dg, wk, DK[i], value("u64", P.dis_set_status:get_data(e), DK[i]))
            end
        end
    end
end

local function sample_input(P, upd, dg, wk)
    if P.in_drv == nil then return end
    local drv = P.in_drv:get_data(upd)
    if drv == nil then return end
    recv(drv, IN_DRV)
    if P.cam_inhibit then
        put(dg, wk, "player.input.cam_inhibit", value("bool", P.cam_inhibit:get_data(drv), "player.input.cam_inhibit"))
    end
    if P.cmd_upd and P.inhibit and P.inhibit_size then
        local cu = P.cmd_upd:get_data(drv)
        if cu ~= nil then
            recv(cu, CMD_UPD)
            local lst = P.inhibit:get_data(cu)
            put(dg, wk, "player.input.inhibit_n",
                lst ~= nil and list_count(P.inhibit_size, lst, glist("System.UInt32"), "player.input.inhibit_n") or 0)
        end
    end
end

local function sample_cam(P, upd, dg, wk)
    if P.cam then
        local cam = P.cam:get_data(upd)
        if cam ~= nil then
            recv(cam, CAM_CTL)
            if P.cam_warp then
                put(dg, wk, "player.cam.player_warp", value("bool", P.cam_warp:get_data(cam), "player.cam.player_warp"))
            end
            if P.cam_switch then
                put(dg, wk, "player.cam.switch_control",
                    value("bool", P.cam_switch:get_data(cam), "player.cam.switch_control"))
            end
        end
    end
    if P.limiter and P.lim_active then
        local lim = P.limiter:get_data(upd)
        if lim ~= nil then
            recv(lim, LIMITER)
            put(dg, wk, "player.limiter.active", value("bool", P.lim_active:get_data(lim), "player.limiter.active"))
        end
    end
    if P.mini_demo then
        put(dg, wk, "player.mini_demo_skip", value("bool", P.mini_demo:get_data(upd), "player.mini_demo_skip"))
    end
end

local function sample_occupy(P, dg, wk)
    if P.occ == nil then return end
    local med = P.occ:get_data(nil)
    if med == nil then return end
    recv(med, OCC_MED)
    local function cnt(f, sizef, t, key)
        if f == nil or sizef == nil then return end
        local lst = f:get_data(med)
        put(dg, wk, key, lst ~= nil and list_count(sizef, lst, t, key) or 0)
    end
    cnt(P.occ_req, P.occ_req_size, glist("OccupyRequest"), "occupy.requests")
    cnt(P.occ_unlock, P.occ_unlock_size, glist("app.OccupyHandle"), "occupy.unlock_requests")
    cnt(P.occ_managed, P.occ_managed_count, "System.Collections.Generic.Dictionary`2<app.ContextID,System.Object>",
        "occupy.managed")
end

local function sample_chr(P, cm, dg, wk)
    if P.wreq and P.wreq_size then
        local lst = P.wreq:get_data(cm)
        put(dg, wk, "chr.warp_n", lst ~= nil and list_count(P.wreq_size, lst, glist("WarpRequest"), "chr.warp_n") or 0)
    end
end

local function sample_player(sdk, D, dg, wk)
    local P = D.pl
    group("mode", sample_mode, sdk, P, dg, wk)
    local cm = sdk.get_managed_singleton(CHR_MGR)
    if cm == nil or P.handle == nil then return false end
    recv(cm, CHR_MGR)
    group("chr", sample_chr, P, cm, dg, wk)
    group("occupy", sample_occupy, P, dg, wk)
    local h = P.handle:get_data(cm)
    put(dg, wk, "player.handle", h ~= nil)
    if h == nil or P.upd == nil then return false end
    recv(h, PLAYER_HANDLE)
    local upd = P.upd:get_data(h)
    put(dg, wk, "player.updater", upd ~= nil)
    if upd == nil then return false end
    recv(upd, PLAYER_UPD)
    group("player.dis", sample_dis, P, upd, dg, wk)
    group("player.input", sample_input, P, upd, dg, wk)
    group("player.cam", sample_cam, P, upd, dg, wk)
end

local SECTIONS = {
    { "fade", "fade.known", sample_fade }, { "pause", "pause.known", sample_pause },
    { "cp", "cp.known", sample_cp }, { "gui", "gui.known", sample_gui },
    { "player", "player.known", sample_player },
}

local _spare, _wk = {}, {}

-- Digest: a flat key -> primitive table (fade.<i>.*, pause.*, cp.*, gui.*, mode.*, player.*, chr.*, occupy.*). The
-- change ring (oldest first, at most MAX_CHANGES) holds { seq, frame, clock, values } for every sample whose digest
-- differs from the previous one; seq 1 is the baseline with all keys. The ring is truncated when changes_total >
-- #changes.
local function record(dg, now)
    local changed = {}
    if _prev == nil then
        for k in pairs(dg) do changed[#changed + 1] = k end
    else
        for k, v in pairs(dg) do if _prev[k] ~= v then changed[#changed + 1] = k end end
        for k in pairs(_prev) do if dg[k] == nil then changed[#changed + 1] = k end end
    end
    if #changed > 0 then
        table.sort(changed)
        local values = { __order = changed }
        for _, k in ipairs(changed) do values[k] = dg[k] end
        _stats.changes_total = _stats.changes_total + 1
        _ring[#_ring + 1] = { seq = _stats.samples, frame = _stats.frames, clock = now, values = values,
            __order = { "seq", "frame", "clock", "values" } }
        while #_ring > M.MAX_CHANGES do table.remove(_ring, 1) end
    end
end

local function take(sdk, now)
    local D = metadata(sdk)
    _stats.samples = _stats.samples + 1
    local dg = _spare
    for k in pairs(dg) do dg[k] = nil end
    for _, sec in ipairs(SECTIONS) do
        local wk = _wk
        for i = #wk, 1, -1 do wk[i] = nil end
        local ok, err = pcall(sec[3], sdk, D, dg, wk)
        if not ok then
            for _, k in ipairs(wk) do dg[k] = nil end
            fail(err)
        elseif err == false then
            ok = false       -- section not present (e.g. no player yet): known=false, keys kept, no error
        end
        dg[sec[2]] = ok
        _sec_ok[sec[1]] = ok
    end
    dg["mode.phase"] = _phase
    record(dg, now)
    _spare, _prev = _prev or {}, dg
    _stats.clock = now
end

local function sample_now(sdk, now)
    local ok, err = pcall(take, sdk, now)
    if not ok then
        fail(err)
        for k in pairs(_sec_ok) do _sec_ok[k] = false end
    end
    _last_at = now
end

local function valid_clock(now) return type(now) == "number" and now == now end

-- Per-frame entry (cheap when not due). `now`: caller clock in seconds (os.clock).
function M.sample(sdk, now)
    _stats.frames = _stats.frames + 1
    if not valid_clock(now) then return end
    if _last_at ~= nil and now >= _last_at and now - _last_at < M.SAMPLE_INTERVAL then return end
    sample_now(sdk, now)
end

-- ---------------------------------------------------------------------------
-- Block (2 Hz snapshot)
-- ---------------------------------------------------------------------------
local BLOCK_ORDER = { "schema", "known", "read_sequence", "clock", "samples", "frames", "error_count",
    "last_error", "mode_phase", "fade", "pause", "checkpoint", "gui", "player", "unresolved",
    "changes_total", "truncated", "changes" }
local FADE_ORDER = { "known", "controllers_total", "controllers" }
local CTL_ORDER = { "index", "present", "phase", "fade_type_hash", "owner_set", "mutex_set", "duration",
    "delay", "busy", "fade_in", "fade_out", "completed", "completed_fade_in", "completed_fade_out" }
local PAUSE_ORDER = { "known", "pause_types", "system_tags", "list_count", "list", "requests_count" }
local PE_ORDER = { "pause_type", "owner_hash", "call_count" }
local CP_ORDER = { "known", "last_access", "use_stage_local", "local_stage_hash", "basement_respawn_hash" }
local GUI_ORDER = { "known", "mutex_set" }
local PLAYER_ORDER = { "known", "handle_present", "updater_present", "disablement_status",
    "disablement_prev", "disablement_by_type", "camera_input_inhibited", "inhibit_commands_count",
    "camera_player_warp", "camera_switch_control", "action_limiter_active", "mini_demo_skipping",
    "setup_requested", "setup_completed", "playable_in_game_mode", "fall_warped", "restart_requested",
    "play_mode", "warp_requests_count", "occupy_requests", "occupy_unlock_requests", "occupy_managed" }

local function player_block(dg, known)
    local by_type = {}
    local n = dg["player.dis.n"] or 0
    for i = 0, math.min(n, M.MAX_SETTERS) - 1 do
        if dg[DK[i]] == nil then break end
        by_type[#by_type + 1] = dg[DK[i]]
    end
    return { known = known == true, handle_present = dg["player.handle"], updater_present = dg["player.updater"],
        disablement_status = dg["player.dis.status"], disablement_prev = dg["player.dis.prev"],
        disablement_by_type = by_type, camera_input_inhibited = dg["player.input.cam_inhibit"],
        inhibit_commands_count = dg["player.input.inhibit_n"], camera_player_warp = dg["player.cam.player_warp"],
        camera_switch_control = dg["player.cam.switch_control"], action_limiter_active = dg["player.limiter.active"],
        mini_demo_skipping = dg["player.mini_demo_skip"], setup_requested = dg["mode.setup_req"],
        setup_completed = dg["mode.setup_done"], playable_in_game_mode = dg["mode.playable"],
        fall_warped = dg["mode.fall_warped"], restart_requested = dg["mode.restart_req"],
        play_mode = dg["mode.play_mode"], warp_requests_count = dg["chr.warp_n"],
        occupy_requests = dg["occupy.requests"], occupy_unlock_requests = dg["occupy.unlock_requests"],
        occupy_managed = dg["occupy.managed"], __order = PLAYER_ORDER }
end

local function build(read_sequence)
    local dg, have = _prev or {}, _prev ~= nil
    local ok = { fade = have and _sec_ok.fade, pause = have and _sec_ok.pause, cp = have and _sec_ok.cp,
                 gui = have and _sec_ok.gui }
    -- value of digest key `k` when section `sec` is known, else nil (false is preserved)
    local function g(sec, k) if ok[sec] then return dg[k] end return nil end
    local controllers, entries = {}, {}
    local n = g("fade", "fade.n")
    for i = 0, math.min(n or 0, M.MAX_CONTROLLERS) - 1 do
        local K = CK[i]
        controllers[#controllers + 1] = { index = i, present = dg[K.present], phase = dg[K.phase],
            fade_type_hash = dg[K.hash], owner_set = dg[K.owner], mutex_set = dg[K.mutex],
            duration = dg[K.duration], delay = dg[K.delay], busy = dg[K.busy], fade_in = dg[K.fade_in],
            fade_out = dg[K.fade_out], completed = dg[K.completed],
            completed_fade_in = dg[K.completed_fade_in], completed_fade_out = dg[K.completed_fade_out],
            __order = CTL_ORDER }
    end
    local pn = g("pause", "pause.n")
    for i = 0, math.min(pn or 0, M.MAX_PAUSE_ENTRIES) - 1 do
        local K = PK[i]
        entries[#entries + 1] = { pause_type = dg[K.type], owner_hash = dg[K.owner], call_count = dg[K.count],
            __order = PE_ORDER }
    end
    local changes = {}
    for i, c in ipairs(_ring) do changes[i] = c end
    local unresolved = {}
    for i, u in ipairs(_unresolved or {}) do unresolved[i] = u end
    return { schema = M.SCHEMA, known = (ok.fade and ok.pause and ok.cp and ok.gui) == true,
        read_sequence = seq_or_nil(read_sequence), clock = _stats.clock, samples = _stats.samples,
        frames = _stats.frames, error_count = _stats.errors, last_error = _stats.last_error,
        mode_phase = _phase,
        fade = { known = ok.fade == true, controllers_total = n, controllers = controllers, __order = FADE_ORDER },
        pause = { known = ok.pause == true, pause_types = g("pause", "pause.types"),
            system_tags = g("pause", "pause.tags"), list_count = pn, list = entries,
            requests_count = g("pause", "pause.req"), __order = PAUSE_ORDER },
        checkpoint = { known = ok.cp == true, last_access = g("cp", "cp.last"),
            use_stage_local = g("cp", "cp.use_local"), local_stage_hash = g("cp", "cp.local"),
            basement_respawn_hash = g("cp", "cp.basement"), __order = CP_ORDER },
        gui = { known = ok.gui == true, mutex_set = g("gui", "gui.mutex"), __order = GUI_ORDER },
        player = player_block(have and dg or {}, have and _sec_ok.player),
        unresolved = unresolved, changes_total = _stats.changes_total,
        truncated = _stats.changes_total > #changes, changes = changes, __order = BLOCK_ORDER }
end

-- Block with nothing sampled (no engine access).
function M.unknown_block(read_sequence)
    return { schema = M.SCHEMA, known = false, read_sequence = seq_or_nil(read_sequence), clock = nil,
        samples = _stats.samples, frames = _stats.frames, error_count = _stats.errors,
        last_error = _stats.last_error, mode_phase = _phase,
        fade = { known = false, controllers_total = nil, controllers = {}, __order = FADE_ORDER },
        pause = { known = false, pause_types = nil, system_tags = nil, list_count = nil, list = {},
            requests_count = nil, __order = PAUSE_ORDER },
        checkpoint = { known = false, last_access = nil, use_stage_local = nil, local_stage_hash = nil,
            basement_respawn_hash = nil, __order = CP_ORDER },
        gui = { known = false, mutex_set = nil, __order = GUI_ORDER },
        player = player_block({}, false),
        unresolved = {}, changes_total = 0, truncated = false, changes = {}, __order = BLOCK_ORDER }
end

-- 2 Hz snapshot read: records `phase` (this poll's game_mode.current_phase, int|nil), takes
-- a fresh sample (so phase changes land in the ring promptly) and returns the block.
function M.read(sdk, read_sequence, now, phase)
    if type(phase) == "number" and phase == phase and phase == math.floor(phase)
        and phase >= I32_MIN and phase <= I32_MAX then _phase = phase else _phase = nil end
    if valid_clock(now) then sample_now(sdk, now) end
    return build(read_sequence)
end

return M
