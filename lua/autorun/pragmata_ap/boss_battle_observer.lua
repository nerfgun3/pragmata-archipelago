-- pragmata_ap.boss_battle_observer: read-only, off-by-default observation of boss battles,
-- independent of chapter flags. observer.lua omits the `boss_battle` block while it is off.
--
--   Poll (<= 2 Hz, field reads only, each under pcall):
--     app.EnemyBattleSystem singleton: _IsBossBattle, _BossObjectID, IsPlayerDead.
--     Unresolved singleton/fields are recorded (poll.unresolved), never guessed.
--     Rising/falling edges of _IsBossBattle go to the `transitions` ring.
--   Hooks (log-only PRE; installed once, never retried):
--     app.analysislog.BossPlayingCollector.onBossEnded(app.GameOccurrenceEndBossInfo):
--       the declaring type, arity and param type are checked first. Reads get_EndBossReason
--       (raw int, plus the enum name when app.GameOccurrenceEndBossReason resolves) and the
--       collector's _BossObjectId. Never alters args; always CALL_ORIGINAL. Rate limited,
--       bounded ring, any error disables recording.
--     app.GameOverManager.requestDisplayGameOverGUI() -> `game_events` kind "game_over"
--       (game timestamp, poll boss id / is_boss_battle / is_player_dead, scene hashes).
--     app.InGameMode.restart(app.InGameStartupContext, System.Action) -> kind "restart"
--       with get_IsTransitionBasement / get_IsTransitionFromMissionMode of the context.
--     Each target is verified independently (declaring type, non-static, exact params); an
--     unverified one is dropped (its hook status says so) without affecting the others.
--
-- Zero reads and zero hooks while off. There is no check source: the data is log-only.
-- Output schema "pragmata.boss_battle/1"; parsed strictly by the developer's diagnostics tooling.

local reflect = require("pragmata_ap.reflect")

local M = {}

local SCHEMA         = "pragmata.boss_battle/1"
local RING_CAP       = 32
local RATE_MAX       = 8
local RATE_WINDOW    = 1.0
local POLL_INTERVAL  = 0.5
local SCENE_HASH_CAP = 64
local MAX_ERROR_LEN  = 120
local MAX_UNRESOLVED = 8
local UINT32_MAX     = 4294967295
local TWO32          = 4294967296
local INT32_MIN, INT32_MAX = -2147483648, 2147483647

local MANAGER   = "app.EnemyBattleSystem"
local COLLECTOR = "app.analysislog.BossPlayingCollector"
local INFO_TYPE = "app.GameOccurrenceEndBossInfo"
local REASON_ENUM = "app.GameOccurrenceEndBossReason"
local GAMEOVER_TYPE = "app.GameOverManager"
local RESTART_TYPE  = "app.InGameMode"
local CTX_TYPE      = "app.InGameStartupContext"
local TARGET = { kind = "on_boss_ended", type_name = COLLECTOR, name = "onBossEnded",
                 sig = "onBossEnded(app.GameOccurrenceEndBossInfo)" }

local HOOK_ORDER  = { "on_boss_ended", "on_game_over", "on_restart" }
local POLL_ORDER  = { "is_boss_battle", "boss_object_id", "is_player_dead", "read_errors", "unresolved" }
local TRANS_ORDER = { "tseq", "edge", "boss_object_id", "is_player_dead", "game_timestamp",
                      "phase", "is_playable", "scene_hashes" }
local EVENT_ORDER = { "wseq", "reason", "reason_name", "boss_object_id", "object_type", "arg_type",
                      "game_timestamp", "phase", "is_playable", "scene_hashes" }
local GEVENT_ORDER = { "gseq", "kind", "game_timestamp", "boss_object_id", "is_boss_battle", "is_player_dead",
                       "transition_basement", "transition_from_mission", "phase", "is_playable", "scene_hashes" }
local COUNTER_ORDER = { "polls", "read_errors", "battle_starts", "battle_ends", "end_events", "dropped",
                        "game_overs", "restarts" }
local BLOCK_ORDER = { "schema", "enabled", "known", "state", "blocker", "truncated", "boot_id", "hooks",
                      "poll", "transitions", "events", "game_events", "next_tseq", "next_wseq", "next_gseq",
                      "counters", "last_error" }

local _enabled, _state, _blocker = false, "off", nil
local _attempted, _faulted, _last_error = false, false, nil
local _hook = nil                -- armed | unverified | hook_failed
local _hook_go, _hook_rs = nil, nil
local _md_basement, _md_mission = nil, nil
local _rs_skip = false
local _gevents, _gcount, _next_gseq = {}, 0, 0
local _grate = { ts = {}, i = 1 }
local _info_skip = false
local _md_reason = nil
local _call_original = nil
local _enum_names, _enum_tried = nil, false
local _events, _ecount, _next_wseq = {}, 0, 0
local _trans, _tcount, _next_tseq = {}, 0, 0
local _truncated, _dropped = false, 0
local _rate = { ts = {}, i = 1 }
local _own_boot_id = nil
local _ctx_scene, _ctx_phase, _ctx_playable = {}, nil, nil
local _poll = { is_boss_battle = nil, boss_object_id = nil, is_player_dead = nil }
local _unresolved, _unresolved_set = {}, {}
local _counters = { polls = 0, read_errors = 0, battle_starts = 0, battle_ends = 0, end_events = 0,
                    game_overs = 0, restarts = 0 }
local _last_poll_at = nil
local _prev_battle = nil
local _last_boss_id = nil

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

function M.enabled() return _enabled end
function M.install_attempted() return _attempted end

-- ---------------------------------------------------------------------------
-- Helpers
-- ---------------------------------------------------------------------------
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

local function u32(v)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    if v >= 0 and v <= UINT32_MAX then return v end
    if v >= INT32_MIN and v < 0 then return v + TWO32 end
    return nil
end

local function i32(v)
    if type(v) == "number" and v == v and v == math.floor(v) and v >= INT32_MIN and v <= INT32_MAX then
        return v
    end
    return nil
end

local function bool(v)
    if type(v) == "boolean" then return v end
    return nil
end

local function note_unresolved(name)
    if _unresolved_set[name] or #_unresolved >= MAX_UNRESOLVED then return end
    _unresolved_set[name] = true
    _unresolved[#_unresolved + 1] = name
end

local function drop()
    _truncated = true
    _dropped = _dropped + 1
end

local function rate_ok(now, r)
    r = r or _rate
    local oldest = r.ts[r.i]
    if oldest ~= nil and (now - oldest) < RATE_WINDOW then return false end
    r.ts[r.i] = now
    r.i = (r.i % RATE_MAX) + 1
    return true
end

local function push(ring, count, ev)
    if count < RING_CAP then
        count = count + 1
        ring[count] = ev
    else
        for i = 2, count do ring[i - 1] = ring[i] end
        ring[count] = ev
    end
    return count
end

local function resolve_method(sdk_, type_name, sig, name)
    local ok, td = pcall(sdk_.find_type_definition, type_name)
    if not ok or td == nil then return nil end
    local md = nil
    local ok2, m = pcall(function() return td:get_method(sig) end)
    if ok2 then md = m end
    if md == nil then
        local ok3, m3 = pcall(function() return td:get_method(name) end)
        if ok3 then md = m3 end
    end
    return md
end

-- Non-static method with the exact arity, ordered param full names and declaring type.
local function method_ok(md, params, declaring)
    local skipped = false
    local ok, good = pcall(function()
        if md:is_static() ~= false then return false end
        if md:get_num_params() ~= #params then return false end
        local pts = md:get_param_types()
        for i, want in ipairs(params) do
            if full_name(pts and pts[i]) ~= want then return false end
        end
        if #params >= 1 then
            local vok, vt = pcall(function() return pts[1]:is_value_type() end)
            if not (vok and vt == false) then skipped = true end
        end
        if declaring == nil then return true end
        return full_name(md:get_declaring_type()) == declaring
    end)
    return ok and good == true, skipped
end

-- ---------------------------------------------------------------------------
-- Hook
-- ---------------------------------------------------------------------------
local record_pre, record_game_over, record_restart

local function make_pre(sdk_, rec)
    return function(args)
        if _enabled and not _faulted then
            local ok, err = pcall(rec, sdk_, args)
            if not ok then fault("hook_error", err) end
        end
        return _call_original
    end
end

local function post_identity(retval) return retval end

-- Optional extra target: verify independently, install once, report its own status.
local function install_extra(sdk_, type_name, name, sig, params, rec)
    local md = resolve_method(sdk_, type_name, sig, name)
    local mok, skipped = false, false
    if md ~= nil then mok, skipped = method_ok(md, params, type_name) end
    if not mok then return "unverified", false end
    if pcall(sdk_.hook, md, make_pre(sdk_, rec), post_identity) then return "armed", skipped end
    return "hook_failed", false
end

local function install_extras(sdk_)
    _hook_go = install_extra(sdk_, GAMEOVER_TYPE, "requestDisplayGameOverGUI",
                             "requestDisplayGameOverGUI()", {}, record_game_over)
    local bmd = resolve_method(sdk_, CTX_TYPE, "get_IsTransitionBasement()", "get_IsTransitionBasement")
    local mmd = resolve_method(sdk_, CTX_TYPE, "get_IsTransitionFromMissionMode()",
                               "get_IsTransitionFromMissionMode")
    if bmd ~= nil and method_ok(bmd, {}, CTX_TYPE) then _md_basement = bmd end
    if mmd ~= nil and method_ok(mmd, {}, CTX_TYPE) then _md_mission = mmd end
    if _md_basement ~= nil and _md_mission ~= nil then
        _hook_rs, _rs_skip = install_extra(sdk_, RESTART_TYPE, "restart",
                                           "restart(app.InGameStartupContext,System.Action)",
                                           { CTX_TYPE, "System.Action" }, record_restart)
    else
        _hook_rs = "unverified"
    end
end

-- deps = { sdk = <sdk> }. Installs once; never retries.
function M.try_install(deps)
    if not _enabled then return M.status() end
    if _attempted then return M.status() end
    _attempted = true
    local ok, err = pcall(function()
        local sdk_ = deps and deps.sdk
        if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function"
                or type(sdk_.to_managed_object) ~= "function"
                or type(sdk_.find_type_definition) ~= "function" then
            _state, _blocker = "failed", "sdk_unavailable"
            return
        end
        _call_original = sdk_.PreHookResult and sdk_.PreHookResult.CALL_ORIGINAL
        local rmd = resolve_method(sdk_, INFO_TYPE, "get_EndBossReason()", "get_EndBossReason")
        if rmd ~= nil and method_ok(rmd, {}, nil) then _md_reason = rmd end
        local md = resolve_method(sdk_, TARGET.type_name, TARGET.sig, TARGET.name)
        local mok, skipped = false, false
        if md ~= nil then mok, skipped = method_ok(md, { INFO_TYPE }, COLLECTOR) end
        if not mok then
            _hook = "unverified"
            _state, _blocker = "failed", "no_target_armed"
            install_extras(sdk_)
            return
        end
        _info_skip = skipped
        if pcall(sdk_.hook, md, make_pre(sdk_, record_pre), post_identity) then
            _hook = "armed"
            _state, _blocker = "armed", nil
        else
            _hook = "hook_failed"
            _state, _blocker = "failed", "no_target_armed"
        end
        install_extras(sdk_)
    end)
    if not ok then fault("install_error", err) end
    return M.status()
end

-- Enum name table (cold path, built once): raw value -> field name.
local function enum_name(raw)
    if not _enum_tried then
        _enum_tried = true
        pcall(function()
            local td = sdk.find_type_definition(REASON_ENUM)
            if td == nil then return end
            local names = {}
            for _, f in ipairs(td:get_fields()) do
                if f:is_static() then
                    local v = f:get_data(nil)
                    local n = f:get_name()
                    if type(v) == "number" and type(n) == "string" then names[v] = n end
                end
            end
            _enum_names = names
        end)
    end
    local n = _enum_names and _enum_names[raw]
    if type(n) == "string" and n ~= "" and #n <= 128 and not string.find(n, "[%c\127]") then return n end
    return nil
end

record_pre = function(sdk_, args)
    if args == nil then drop(); return end
    local this = sdk_.to_managed_object(args[2])
    local tn = runtime_type(this)
    if tn == nil or tn ~= COLLECTOR then drop(); return end   -- exact runtime type only
    local now = clock()
    if not rate_ok(now) then drop(); return end
    local ev = {
        wseq = _next_wseq, reason = nil, reason_name = nil,
        boss_object_id = u32(field(this, "_BossObjectId")),
        object_type = tn, arg_type = nil,
        game_timestamp = math.floor(now * 1000),
        phase = _ctx_phase, is_playable = _ctx_playable, scene_hashes = _ctx_scene,
        __order = EVENT_ORDER,
    }
    if not _info_skip then
        local ok, info = pcall(sdk_.to_managed_object, args[3])
        if ok and info ~= nil then
            ev.arg_type = runtime_type(info)
            local raw = nil
            if _md_reason ~= nil then
                local cok, v = pcall(function() return _md_reason:call(info) end)
                if cok then raw = v end
            end
            if raw == nil then raw = field(info, "_EndBossReason") end
            ev.reason = i32(raw)
            if ev.reason ~= nil then ev.reason_name = enum_name(ev.reason) end
        end
    end
    _next_wseq = _next_wseq + 1
    _counters.end_events = _counters.end_events + 1
    _ecount = push(_events, _ecount, ev)
end

local function game_event(kind, now)
    local ev = {
        gseq = _next_gseq, kind = kind, game_timestamp = math.floor(now * 1000),
        boss_object_id = _poll.boss_object_id, is_boss_battle = _poll.is_boss_battle,
        is_player_dead = _poll.is_player_dead, transition_basement = nil, transition_from_mission = nil,
        phase = _ctx_phase, is_playable = _ctx_playable, scene_hashes = _ctx_scene,
        __order = GEVENT_ORDER,
    }
    return ev
end

local function push_game_event(ev)
    _next_gseq = _next_gseq + 1
    _gcount = push(_gevents, _gcount, ev)
end

record_game_over = function(sdk_, args)
    if args == nil then drop(); return end
    local tn = runtime_type(sdk_.to_managed_object(args[2]))
    if tn == nil or tn ~= GAMEOVER_TYPE then drop(); return end   -- exact runtime type only
    local now = clock()
    if not rate_ok(now, _grate) then drop(); return end
    _counters.game_overs = _counters.game_overs + 1
    push_game_event(game_event("game_over", now))
end

record_restart = function(sdk_, args)
    if args == nil then drop(); return end
    local tn = runtime_type(sdk_.to_managed_object(args[2]))
    if tn == nil or tn ~= RESTART_TYPE then drop(); return end
    local now = clock()
    if not rate_ok(now, _grate) then drop(); return end
    local ev = game_event("restart", now)
    if not _rs_skip then
        local ok, ctx = pcall(sdk_.to_managed_object, args[3])
        if ok and ctx ~= nil and runtime_type(ctx) == CTX_TYPE then
            local bok, b = pcall(function() return _md_basement:call(ctx) end)
            local mok, m = pcall(function() return _md_mission:call(ctx) end)
            if bok then ev.transition_basement = bool(b) end
            if mok then ev.transition_from_mission = bool(m) end
        end
    end
    _counters.restarts = _counters.restarts + 1
    push_game_event(ev)
end

-- ---------------------------------------------------------------------------
-- Poll side (observer.build_snapshot)
-- ---------------------------------------------------------------------------
local function sample_ctx(ctx)
    local scene = {}
    local src = ctx and ctx.scene_hashes
    if type(src) == "table" and not src.incomplete and not src.truncated and #src <= SCENE_HASH_CAP then
        local seen = {}
        for i = 1, #src do
            local h = src[i]
            if type(h) ~= "number" or h ~= math.floor(h) or h < 0 or h > UINT32_MAX then
                scene = {}
                break
            end
            if not seen[h] then seen[h] = true; scene[#scene + 1] = h end
        end
    end
    local phase, playable = nil, nil
    local gm = ctx and ctx.game_mode
    if type(gm) == "table" then
        phase = i32(gm.current_phase)
        if type(gm.is_playable) == "boolean" then playable = gm.is_playable end
    end
    _ctx_scene, _ctx_phase, _ctx_playable = scene, phase, playable
end

local function edge(kind, now)
    local ev = {
        tseq = _next_tseq, edge = kind, boss_object_id = _last_boss_id,
        is_player_dead = _poll.is_player_dead, game_timestamp = math.floor(now * 1000),
        phase = _ctx_phase, is_playable = _ctx_playable, scene_hashes = _ctx_scene,
        __order = TRANS_ORDER,
    }
    _next_tseq = _next_tseq + 1
    if kind == "start" then
        _counters.battle_starts = _counters.battle_starts + 1
    else
        _counters.battle_ends = _counters.battle_ends + 1
    end
    _tcount = push(_trans, _tcount, ev)
end

local function read_field(mgr, name, alt)
    local ok, v = pcall(function() return mgr:get_field(name) end)
    if (not ok or v == nil) and alt ~= nil then
        ok, v = pcall(function() return mgr:get_field(alt) end)
    end
    if not ok then
        _counters.read_errors = _counters.read_errors + 1
        note_unresolved("field:" .. name)
        return nil
    end
    if v == nil then note_unresolved("field:" .. name) end
    return v
end

local function do_poll(now)
    _counters.polls = _counters.polls + 1
    local mgr = reflect.singleton(MANAGER)
    if mgr == nil then
        note_unresolved("singleton:" .. MANAGER)
        _poll.is_boss_battle, _poll.boss_object_id, _poll.is_player_dead = nil, nil, nil
        return
    end
    local battle = bool(read_field(mgr, "_IsBossBattle"))
    local id = u32(read_field(mgr, "_BossObjectID"))
    local dead = bool(read_field(mgr, "IsPlayerDead", "_IsPlayerDead"))
    _poll.is_boss_battle, _poll.boss_object_id, _poll.is_player_dead = battle, id, dead
    if battle ~= nil then
        if id ~= nil and id ~= 0 then _last_boss_id = id end
        if battle == true and _prev_battle ~= true then
            edge("start", now)
        elseif battle == false and _prev_battle == true then
            edge("end", now)
        end
        _prev_battle = battle
    end
end

-- ctx = { scene_hashes, game_mode }. Throttled, never raises.
function M.sample(ctx)
    local ok, err = pcall(function()
        if not _enabled or _faulted then return end
        sample_ctx(ctx)
        local now = clock()
        if _last_poll_at ~= nil and now >= _last_poll_at and now - _last_poll_at < POLL_INTERVAL then return end
        _last_poll_at = now
        do_poll(now)
    end)
    if not ok then fault("poll_error", err) end
end

-- ---------------------------------------------------------------------------
-- Block
-- ---------------------------------------------------------------------------
local function hooks_obj()
    local s = _hook
    if s == nil then
        if not _enabled then s = "off"
        elseif _attempted then s = "not_installed"
        else s = "pending" end
    end
    local function extra(v)
        if v ~= nil then return v end
        if not _enabled then return "off" end
        return _attempted and "not_installed" or "pending"
    end
    return { on_boss_ended = s, on_game_over = extra(_hook_go), on_restart = extra(_hook_rs),
             __order = HOOK_ORDER }
end

local function counters_obj()
    return { polls = _counters.polls, read_errors = _counters.read_errors,
             battle_starts = _counters.battle_starts, battle_ends = _counters.battle_ends,
             end_events = _counters.end_events, dropped = _dropped,
             game_overs = _counters.game_overs, restarts = _counters.restarts, __order = COUNTER_ORDER }
end

local function poll_obj(on)
    local u = {}
    if on then for i, n in ipairs(_unresolved) do u[i] = n end end
    local p = on and _poll or {}
    return {
        is_boss_battle = p.is_boss_battle,
        boss_object_id = p.boss_object_id,
        is_player_dead = p.is_player_dead,
        read_errors = on and _counters.read_errors or 0,
        unresolved = u, __order = POLL_ORDER,
    }
end

local function disabled_block(boot_id)
    return {
        schema = SCHEMA, enabled = false, known = false, state = "off", blocker = nil,
        truncated = false, boot_id = boot_id, hooks = hooks_obj(), poll = poll_obj(false),
        transitions = {}, events = {}, game_events = {}, next_tseq = 0, next_wseq = 0, next_gseq = 0,
        counters = { polls = 0, read_errors = 0, battle_starts = 0, battle_ends = 0,
                     end_events = 0, dropped = 0, game_overs = 0, restarts = 0, __order = COUNTER_ORDER },
        last_error = nil, __order = BLOCK_ORDER,
    }
end

function M.block(boot_id)
    if type(boot_id) ~= "string" then
        if _own_boot_id == nil then _own_boot_id = string.format("bb-%d", math.floor(clock() * 1000)) end
        boot_id = _own_boot_id
    end
    if not _enabled then return disabled_block(boot_id) end
    local ok, b = pcall(function()
        local events, trans, gev = {}, {}, {}
        for i = 1, _gcount do gev[i] = _gevents[i] end
        for i = 1, _ecount do events[i] = _events[i] end
        for i = 1, _tcount do trans[i] = _trans[i] end
        return {
            schema = SCHEMA, enabled = true, known = (_state == "armed") and not _faulted,
            state = _state, blocker = _blocker, truncated = _truncated, boot_id = boot_id,
            hooks = hooks_obj(), poll = poll_obj(true), transitions = trans, events = events,
            game_events = gev, next_tseq = _next_tseq, next_wseq = _next_wseq, next_gseq = _next_gseq,
            counters = counters_obj(),
            last_error = _last_error, __order = BLOCK_ORDER,
        }
    end)
    if ok then return b end
    fault("block_error", b)
    local d = disabled_block(boot_id)
    d.enabled, d.state, d.blocker, d.last_error = true, _state, _blocker, _last_error
    return d
end

function M.status()
    return {
        enabled = _enabled, state = _state, blocker = _blocker, hook = _hook, faulted = _faulted,
        events = _ecount, transitions = _tcount, game_events = _gcount,
        hook_game_over = _hook_go, hook_restart = _hook_rs, truncated = _truncated, dropped = _dropped,
        last_error = _last_error,
    }
end

M._internals = {
    SCHEMA = SCHEMA, RING_CAP = RING_CAP, RATE_MAX = RATE_MAX, RATE_WINDOW = RATE_WINDOW,
    POLL_INTERVAL = POLL_INTERVAL,
}

return M
