-- pragmata_ap.observer: read-only game-state observation for the Archipelago integration.
--
-- Reads a bounded slice of game state and writes one JSON snapshot (schema = 1) to
-- reframework/data/pragmata_ap/observer.json. Writes nothing else and mutates no game state.
-- Every reflection call goes through reflect.lua's pcall choke points, singletons are
-- re-acquired every poll, collection walks are bounded (reflect.MAX_ELEMENTS), and a value
-- that cannot be read is recorded as nil (unknown), never as false. Errors are counted and
-- throttled.

local r = require("pragmata_ap.reflect")
local reads = require("pragmata_ap.game_reads")
-- Opt-in sections: requiring a module performs no engine access, and while a section is
-- disabled build_snapshot omits its key.
local game_mode_observer = require("pragmata_ap.game_mode_observer")
local acquisition_observer = require("pragmata_ap.acquisition_observer")
local state_units_observer = require("pragmata_ap.state_units_observer")
local chapter_state_observer = require("pragmata_ap.chapter_state_observer")
local weapon_levels_observer = require("pragmata_ap.weapon_levels_observer")
local checkpoints_observer = require("pragmata_ap.checkpoints_observer")
local enhance_levels_observer = require("pragmata_ap.enhance_levels_observer")
local mission_state_observer = require("pragmata_ap.mission_state_observer")
local campaign_state_observer = require("pragmata_ap.campaign_state_observer")
local warp_state_observer = require("pragmata_ap.warp_state_observer")
local popup_capture_observer = require("pragmata_ap.popup_capture_observer")
local weapon_pickup_observer = require("pragmata_ap.weapon_pickup_observer")
local boss_battle_observer = require("pragmata_ap.boss_battle_observer")
local save_observer = require("pragmata_ap.save_observer")
-- Optional: a missing reward_gate module means no `reward_suppress` block.
local reward_gate = nil
do
    local gok, g = pcall(require, "pragmata_ap.reward_gate")
    if gok and type(g) == "table" then reward_gate = g end
end

local M = {}

function M.set_popup_capture_enabled(on)
    return popup_capture_observer.set_enabled(on == true)
end

function M.set_weapon_pickup_enabled(on)
    return weapon_pickup_observer.set_enabled(on == true)
end

function M.set_boss_battle_enabled(on)
    return boss_battle_observer.set_enabled(on == true)
end

function M.set_save_observer_enabled(on)
    return save_observer.set_enabled(on == true)
end

-- ---------------------------------------------------------------------------
-- Game-mode diagnostic (opt-in, off by default)
-- ---------------------------------------------------------------------------
-- Records raw game-mode / phase values from app.MainModeManager (see game_mode_observer.lua).
-- While off, no lookup is made and `game_mode` is omitted. Evidence only: nothing gates on it.
local _game_mode_enabled = false

-- Strict boolean: any non-boolean coerces to false (fail closed).
function M.set_game_mode_enabled(on)
    _game_mode_enabled = (on == true)
    return _game_mode_enabled
end

function M.game_mode_enabled()
    return _game_mode_enabled
end

-- ---------------------------------------------------------------------------
-- State-unit bits (opt-in, off by default): see read_state_units and
-- state_units_observer.lua.
-- ---------------------------------------------------------------------------
-- While off there is no StateManager lookup and no `state_units` key. While on, each snapshot
-- reads StateBits for the watch list (field-only, raw values); each block carries the
-- `read_sequence` of the snapshot that read it.
local _state_units_enabled = false
local _state_units_watch = {}          -- validated, sorted uint32 hashes

-- Strict boolean; any other value coerces to false (fail closed).
function M.set_state_units_enabled(on)
    _state_units_enabled = (on == true)
    return _state_units_enabled
end

function M.state_units_enabled()
    return _state_units_enabled
end

-- Replace the watch list (distinct uint32 hashes, <= cap). An invalid list is rejected whole and
-- the watch becomes empty. Returns (accepted, watched_count).
function M.set_state_units_watch(list)
    local w = state_units_observer.normalize_watch(list)
    state_units_observer.reset()
    if w == nil then
        _state_units_watch = {}
        return false, 0
    end
    _state_units_watch = w
    return true, #w
end

function M.state_units_watch_count()
    return #_state_units_watch
end

-- ---------------------------------------------------------------------------
-- Chapter state: see read_chapter_state. While on, one field-only read per ~1 s; the last block
-- is re-emitted between reads with its own read_sequence.
-- ---------------------------------------------------------------------------
local _chapter_state_enabled = false

function M.set_chapter_state_enabled(on)
    _chapter_state_enabled = (on == true)
    if not _chapter_state_enabled then chapter_state_observer.reset() end
    return _chapter_state_enabled
end

-- Mission state: see read_mission_state. While on, one field-only read per ~1 s.
local _mission_state_enabled = false

function M.set_mission_state_enabled(on)
    _mission_state_enabled = (on == true)
    if not _mission_state_enabled then mission_state_observer.reset() end
    return _mission_state_enabled
end

-- Campaign state: see read_campaign_state.
local _campaign_state_enabled = false

function M.set_campaign_state_enabled(on)
    _campaign_state_enabled = (on == true)
    if not _campaign_state_enabled then campaign_state_observer.reset() end
    return _campaign_state_enabled
end

function M.campaign_state_enabled()
    return _campaign_state_enabled
end

-- Weapon levels: see read_weapon_levels. While on, one field-only read per ~1 s.
local _weapon_levels_enabled = false

function M.set_weapon_levels_enabled(on)
    _weapon_levels_enabled = (on == true)
    if not _weapon_levels_enabled then weapon_levels_observer.reset() end
    return _weapon_levels_enabled
end

-- Checkpoints: see read_checkpoints. While on, one field-only read per ~1 s.
local _checkpoints_enabled = false

function M.set_checkpoints_enabled(on)
    _checkpoints_enabled = (on == true)
    if not _checkpoints_enabled then checkpoints_observer.reset() end
    return _checkpoints_enabled
end

-- Enhance levels: see read_enhance_levels. While on, one field-only read per ~1 s.
local _enhance_levels_enabled = false

function M.set_enhance_levels_enabled(on)
    _enhance_levels_enabled = (on == true)
    if not _enhance_levels_enabled then enhance_levels_observer.reset() end
    return _enhance_levels_enabled
end

-- Warp state: see read_warp_state. While off, sample_warp_state() returns at once.
local _warp_state_enabled = false

function M.set_warp_state_enabled(on)
    _warp_state_enabled = (on == true)
    if not _warp_state_enabled then warp_state_observer.reset() end
    return _warp_state_enabled
end

-- ---------------------------------------------------------------------------
-- Engine identifiers (type, method and field names are game facts)
-- ---------------------------------------------------------------------------
local T_SAVE        = "app.SaveDataManager"
-- Player-presence evidence only (see read_player_presence); only the two cached handle fields
-- are read.
local T_CHARACTER   = "app.CharacterManager"
-- Field reads only; a handle is never dereferenced or serialised.
local F_CACHED_PLAYER_HANDLE      = "CachedPlayerHandle"
local F_CACHED_MISSION_PLAYER_HANDLE = "CachedMissionModePlayerHandle"
local PLAYER_HANDLE_FIELDS = { F_CACHED_PLAYER_HANDLE, F_CACHED_MISSION_PLAYER_HANDLE }

local SIG_GET_IS_BUSY    = "get_IsBusy()"

-- ---------------------------------------------------------------------------
-- Method lookup
-- ---------------------------------------------------------------------------
local function _clock()
    local ok, t = pcall(os.clock)
    if ok and type(t) == "number" then return t end
    return 0
end

-- Resolves a method by type name and signature through the shared cache in game_reads.
local function method(type_name, signature, _label)
    return reads.cached_method(type_name, signature)
end

-- ---------------------------------------------------------------------------
-- Error throttling
-- ---------------------------------------------------------------------------
-- Reads that could not complete are counted, so the snapshot can say "unavailable" instead of
-- implying an empty value.
local _errors = {}       -- tag -> count

local function note_error(tag)
    _errors[tag] = (_errors[tag] or 0) + 1
end

local function reset_errors()
    _errors = {}
end

-- ---------------------------------------------------------------------------
-- Readiness
-- ---------------------------------------------------------------------------

-- SaveDataManager.get_IsBusy() as an ambiguous hint: neither value proves a save succeeded or is
-- safe to start. Nothing keys off it.
local function save_busy()
    local mgr = r.singleton(T_SAVE)
    if mgr == nil then return nil end
    local m = method(T_SAVE, SIG_GET_IS_BUSY, "save_busy")
    if m ~= nil then
        local v = r.call(m, mgr)
        if type(v) == "boolean" then return v end
    end
    local v2 = r.safe(function() return mgr:call("get_IsBusy") end)
    if type(v2) == "boolean" then return v2 end
    return nil
end

-- ---------------------------------------------------------------------------
-- Player presence (evidence only: not gameplay state, not loaded-save identity)
-- ---------------------------------------------------------------------------
-- Reads the two cached player-handle fields on app.CharacterManager as a presence signal. It is
-- not promoted to readiness.in_gameplay: a cached handle can stay non-nil in a menu.
-- State per field: "unknown" (manager or field metadata unreadable, or the read raised; never
-- reported as absent), "absent" (metadata validated, value read cleanly as nil) or "present"
-- (read cleanly as non-nil; only its Lua type is kept, never the object or a pointer).
-- Field metadata (reflect.field_layout_meta) is validated before the value is read: two field
-- reads per poll, no method calls, no hooks.
-- Returns plain data: { manager_resolved, fields = { { name, state, declared_type, value_lua_type }, ... } }.
local function read_player_presence()
    local out = {
        manager_resolved = false,
        fields = {},
        __order = { "manager_resolved", "fields" },
    }

    local mgr = r.singleton(T_CHARACTER)
    if mgr == nil then
        note_error("character_manager_unavailable")
        for _, fname in ipairs(PLAYER_HANDLE_FIELDS) do
            out.fields[#out.fields + 1] = {
                name = fname,
                state = "unknown",
                declared_type = nil,       -- unknown
                value_lua_type = nil,      -- value never read
                __order = { "name", "state", "declared_type", "value_lua_type" },
            }
        end
        return out
    end
    out.manager_resolved = true

    local mgr_td = r.type_of(mgr)

    for _, fname in ipairs(PLAYER_HANDLE_FIELDS) do
        local entry = {
            name = fname,
            state = "unknown",
            declared_type = nil,
            value_lua_type = nil,
            __order = { "name", "state", "declared_type", "value_lua_type" },
        }

        -- .present=false means the field is not enumerable here: unknown, never "absent".
        local meta = nil
        if mgr_td ~= nil then
            meta = r.field_layout_meta(mgr_td, fname)
        end
        if meta ~= nil and meta.present then
            entry.declared_type = meta.type       -- string | nil (unknown)
            -- pcall ok flag kept (r.field would collapse a raised error to nil): a failed read is
            -- unknown, a clean nil is absent.
            local ok, v = pcall(function() return mgr:get_field(fname) end)
            if not ok then
                note_error("player_handle_read_failed")
            else
                entry.value_lua_type = type(v)     -- "nil" when absent
                if v == nil then
                    entry.state = "absent"
                    note_error("player_handle_absent")
                else
                    entry.state = "present"
                end
            end
        else
            -- Metadata unreadable: unknown, never absent; the raw value is not read.
            note_error("player_handle_metadata_unknown")
        end

        out.fields[#out.fields + 1] = entry
    end

    return out
end

-- Game-mode diagnostic: the bridge between build_snapshot and game_mode_observer.lua.
-- Returns nil while disabled (no engine read, `game_mode` omitted). Otherwise delegates to
-- game_mode_observer.build() (primitives only, no handles retained); a nil/raise becomes an
-- "unavailable" record. Evidence only: it never sets readiness.in_gameplay.
local function read_game_mode()
    if not _game_mode_enabled then
        return nil
    end
    local rec = r.safe(function() return game_mode_observer.build() end)
    if type(rec) ~= "table" then
        note_error("game_mode_read_failed")
        return {
            status = "unavailable",
            reason = "reader_fault",
            manager_present = nil,
            manager_type = nil,
            is_in_gameplay = nil,
            is_mode_transition_requested = nil,
            in_game_mode_present = nil,
            in_game_mode_type = nil,
            current_phase = nil,
            phase_type = nil,
            is_playable = nil,
            __order = {
                "status", "reason", "manager_present", "manager_type",
                "is_in_gameplay", "is_mode_transition_requested",
                "in_game_mode_present", "in_game_mode_type",
                "current_phase", "phase_type", "is_playable",
            },
        }
    end
    return rec
end

-- State-unit bits: nil while disabled. Otherwise a fresh field-only read stamped with this
-- snapshot's `sequence`; a failed read yields an unknown block with the same stamp.
local function read_state_units(sequence)
    if not _state_units_enabled then return nil end
    local now = _clock()
    local block = r.safe(function()
        return state_units_observer.read(sdk, _state_units_watch, sequence, now)
    end)
    if type(block) ~= "table" then
        note_error("state_units_read_failed")
        block = r.safe(function()
            return state_units_observer.unknown_block(_state_units_watch, sequence)
        end)
    end
    if type(block) == "table" and block.known ~= true then
        note_error("state_units_unavailable")
    end
    return block
end

-- Scene generation: bumped by build_snapshot whenever the scene set changes or the world is
-- not (known) loaded; both perf caches are dropped when it moves. Declared before
-- read_chapter_state, which uses it (a later local would be a nil global there).
local _scene_gen, _scene_key = 0, nil

local function read_chapter_state(sequence)
    if not _chapter_state_enabled then return nil end
    local now = _clock()
    local before = chapter_state_observer.stats().errors
    local block = r.safe(function()
        return chapter_state_observer.read(sdk, r.guid_string, sequence, now, _scene_gen)
    end)
    if type(block) ~= "table" then
        note_error("chapter_state_read_failed")
        return r.safe(function() return chapter_state_observer.unknown_block(sequence) end)
    end
    if chapter_state_observer.stats().errors > before then note_error("chapter_state_unavailable") end
    return block
end

local function read_mission_state(sequence)
    if not _mission_state_enabled then return nil end
    local now = _clock()
    local before = mission_state_observer.stats().errors
    local block = r.safe(function()
        return mission_state_observer.read(sdk, sequence, now)
    end)
    if type(block) ~= "table" then
        note_error("mission_state_read_failed")
        return r.safe(function() return mission_state_observer.unknown_block(sequence) end)
    end
    if mission_state_observer.stats().errors > before then note_error("mission_state_unavailable") end
    return block
end

local function read_weapon_levels(sequence)
    if not _weapon_levels_enabled then return nil end
    local now = _clock()
    local before = weapon_levels_observer.stats().errors
    local block = r.safe(function() return weapon_levels_observer.read(sdk, sequence, now) end)
    if type(block) ~= "table" then
        note_error("weapon_levels_read_failed")
        return r.safe(function() return weapon_levels_observer.unknown_block(sequence) end)
    end
    if weapon_levels_observer.stats().errors > before then note_error("weapon_levels_unavailable") end
    return block
end

local function read_checkpoints(sequence)
    if not _checkpoints_enabled then return nil end
    local now = _clock()
    local before = checkpoints_observer.stats().errors
    local block = r.safe(function() return checkpoints_observer.read(sdk, sequence, now) end)
    if type(block) ~= "table" then
        note_error("checkpoints_read_failed")
        return r.safe(function() return checkpoints_observer.unknown_block(sequence) end)
    end
    if checkpoints_observer.stats().errors > before then note_error("checkpoints_unavailable") end
    return block
end

local function read_enhance_levels(sequence)
    if not _enhance_levels_enabled then return nil end
    local now = _clock()
    local before = enhance_levels_observer.stats().errors
    local block = r.safe(function() return enhance_levels_observer.read(sdk, sequence, now) end)
    if type(block) ~= "table" then
        note_error("enhance_levels_read_failed")
        return r.safe(function() return enhance_levels_observer.unknown_block(sequence) end)
    end
    if enhance_levels_observer.stats().errors > before then note_error("enhance_levels_unavailable") end
    return block
end

-- Per-frame entry, called from the existing re.on_frame callback in pragmata_ap.lua (no
-- callback of its own). Field reads only, throttled inside the module (SAMPLE_INTERVAL).
function M.sample_warp_state()
    if not _warp_state_enabled then return end
    pcall(warp_state_observer.sample, sdk, _clock())   -- no per-frame closure
end

local function read_warp_state(sequence, phase)
    if not _warp_state_enabled then return nil end
    local now = _clock()
    local before = warp_state_observer.stats().errors
    local block = r.safe(function() return warp_state_observer.read(sdk, sequence, now, phase) end)
    if type(block) ~= "table" then
        note_error("warp_state_read_failed")
        return r.safe(function() return warp_state_observer.unknown_block(sequence) end)
    end
    if warp_state_observer.stats().errors > before then note_error("warp_state_unavailable") end
    return block
end

local function read_campaign_state(sequence)
    if not _campaign_state_enabled then return nil end
    local now = _clock()
    local before = campaign_state_observer.stats().errors
    local block = r.safe(function()
        return campaign_state_observer.read(sdk, sequence, now)
    end)
    if type(block) ~= "table" then
        note_error("campaign_state_read_failed")
        return r.safe(function() return campaign_state_observer.unknown_block(sequence) end)
    end
    if campaign_state_observer.stats().errors > before then note_error("campaign_state_unavailable") end
    return block
end

-- ---------------------------------------------------------------------------
-- Snapshot assembly
-- ---------------------------------------------------------------------------

local SCHEMA = 1
local _boot_id = nil
local _sequence = 0

-- A boot id distinguishes snapshots from different game launches. Derived from
-- os.time/os.clock at first use; purely an identifier, carries no personal data.
local function boot_id()
    if _boot_id ~= nil then return _boot_id end
    local t = r.safe(function() return os.time() end) or 0
    local c = r.safe(function() return math.floor((os.clock() or 0) * 1000) end) or 0
    _boot_id = string.format("%d-%d", t, c)
    return _boot_id
end

-- Per-read timing (diagnostics only; os.clock bookkeeping, bounded: one entry per read name).
local _reads_perf = {}
local function timed(name, fn, ...)
    local c0 = _clock()
    local a, b2, c2 = fn(...)
    local ms = (_clock() - c0) * 1000
    local e = _reads_perf[name]
    if e == nil then
        e = { n = 0, total_ms = 0, max_ms = 0, last_ms = 0, __order = { "n", "total_ms", "max_ms", "last_ms" } }
        _reads_perf[name] = e
    end
    e.n = e.n + 1
    e.total_ms = e.total_ms + ms
    if ms > e.max_ms then e.max_ms = ms end
    e.last_ms = ms
    return a, b2, c2
end

-- Per-read timing table {name -> {n,total_ms,max_ms,last_ms}} (read-only view for the entry's perf block).
function M.perf_reads()
    return _reads_perf
end

-- Build the full snapshot table. Pure assembly over the readers above; any field may be nil
-- (unknown). The caller encodes and writes it.
function M.build_snapshot()
    reset_errors()
    _sequence = _sequence + 1

    local loaded = timed("world_loaded", reads.world_loaded)
    local cur, dst = timed("scene_hashes", reads.scene_hashes)

    local transitioning = reads.is_transitioning(cur, dst)

    -- in_gameplay stays unknown: a loaded world also covers loading screens, cutscenes and menus.
    local in_gameplay = nil

    do
        local parts = {}
        for _, set in ipairs({ cur or {}, dst or {} }) do
            for _, h in ipairs(set) do parts[#parts + 1] = tostring(h) end
            parts[#parts + 1] = "|"
        end
        local key = table.concat(parts, ",")
        if loaded ~= true or cur == nil or key ~= _scene_key then _scene_gen = _scene_gen + 1 end
        _scene_key = key
    end

    local inv = timed("inventory", reads.read_inventory, note_error)
    local col = timed("collectibles", reads.read_collectibles, note_error, _scene_gen)

    -- Opt-in sections are nil while disabled and their keys are omitted.
    local game_mode = timed("game_mode", read_game_mode)

    local state_units = timed("state_units", read_state_units, _sequence)

    local chapter_state = timed("chapter_state", read_chapter_state, _sequence)

    local mission_state = timed("mission_state", read_mission_state, _sequence)

    local campaign_state = timed("campaign_state", read_campaign_state, _sequence)

    local weapon_levels = timed("weapon_levels", read_weapon_levels, _sequence)
    local checkpoints = timed("checkpoints", read_checkpoints, _sequence)
    local enhance_levels = timed("enhance_levels", read_enhance_levels, _sequence)
    -- Warp-state diagnostic (opt-in): hands in this poll's game_mode phase (a primitive).
    local warp_state = timed("warp_state", read_warp_state, _sequence, type(game_mode) == "table"
        and game_mode.current_phase or nil)

    -- Acquisition-hook events (opt-in, off by default). nil when disabled: the
    -- `acquisitions` key is omitted. When enabled, hand the module this poll's scene hashes
    -- and game_mode as primitives (stamped onto later hook events), then take its bounded
    -- ring as the block. No engine read happens here.
    local acquisitions = nil
    if acquisition_observer.enabled() then
        acquisitions = r.safe(function()
            acquisition_observer.sample_context({ scene_hashes = cur, game_mode = game_mode })
            return acquisition_observer.block(boot_id())
        end)
        if acquisitions == nil then note_error("acquisitions_block_failed") end
    end

    -- Native popup capture (opt-in, log-only). nil when disabled: key omitted. One-shot
    -- install once the world is loaded (the module latches; never retried), then this poll's
    -- game_mode primitives are handed in and the bounded ring is taken as the block.
    local popup_capture = nil
    if popup_capture_observer.enabled() then
        popup_capture = r.safe(function()
            if loaded == true and not popup_capture_observer.install_attempted() then
                popup_capture_observer.try_install({ sdk = sdk })
            end
            popup_capture_observer.sample_context({ game_mode = game_mode })
            return popup_capture_observer.block(boot_id())
        end)
        if popup_capture == nil then note_error("popup_capture_block_failed") end
    end

    -- Weapon world-pickup hooks (opt-in, read-only). nil when disabled: key omitted. The
    -- one-shot install runs from the entry point's safe init point (world loaded); here only
    -- this poll's scene hashes and game_mode primitives are handed in and the ring is taken.
    local weapon_pickups = nil
    if weapon_pickup_observer.enabled() then
        weapon_pickups = r.safe(function()
            weapon_pickup_observer.sample_context({ scene_hashes = cur, game_mode = game_mode })
            return weapon_pickup_observer.block(boot_id())
        end)
        if weapon_pickups == nil then note_error("weapon_pickups_block_failed") end
    end

    -- Boss battle observer (opt-in, read-only). nil when disabled: key omitted.
    local boss_battle = nil
    if boss_battle_observer.enabled() then
        boss_battle = r.safe(function()
            boss_battle_observer.sample({ scene_hashes = cur, game_mode = game_mode })
            return boss_battle_observer.block(boot_id())
        end)
        if boss_battle == nil then note_error("boss_battle_block_failed") end
    end

    -- Save observer (opt-in, log-only). nil when disabled: key omitted.
    local save_obs = nil
    if save_observer.enabled() then
        save_obs = r.safe(function()
            save_observer.sample()
            return save_observer.block(boot_id())
        end)
    end

    -- Reward suppression gate: nil when every kind is off. Plain data, no engine read.
    local reward_suppress = nil
    if reward_gate ~= nil and reward_gate.enabled() then
        reward_suppress = r.safe(function() return reward_gate.block() end)
        if reward_suppress == nil then note_error("reward_suppress_block_failed") end
    end

    -- Presence evidence is kept out of readiness (see read_player_presence).
    local presence = timed("player_presence", read_player_presence)

    -- __object forces object encoding so errors is {} (not []) when empty.
    local errors = { __object = true }
    for tag, n in pairs(_errors) do errors[tag] = n end
    if r.last_oversize ~= nil then errors.collection_oversize = r.last_oversize end

    return {
        schema = SCHEMA,
        mode = "observer",
        boot_id = boot_id(),
        sequence = _sequence,
        timestamp = r.safe(function() return os.time() end),
        -- Nested objects carry __order so nil values encode as explicit JSON null, not a dropped
        -- key: consumers must tell "null (unknown)" from "key absent".
        readiness = {
            world_loaded = loaded,            -- bool | nil (unknown)
            in_gameplay = in_gameplay,        -- bool | nil
            transitioning = transitioning,    -- bool | nil
            -- get_IsBusy is ambiguous; it is exposed labelled, never as truth.
            save_busy_ambiguous = save_busy(),
            __order = { "world_loaded", "in_gameplay", "transitioning", "save_busy_ambiguous" },
        },
        scene = {
            current_hashes = cur,             -- list | nil (unknown)
            current_id = reads.scene_id(cur),
            dest_hashes = dst,                -- list | nil
            transitioning = transitioning,
            -- true when a hash list was read only partially; nil otherwise.
            hashes_incomplete = reads.hashes_partial(cur, dst) or nil,
            __order = { "current_hashes", "current_id", "dest_hashes", "transitioning", "hashes_incomplete" },
        },
        inventory = {
            known = inv.known,                -- false => could not read at all
            truncated = inv.truncated,        -- true => id list partial/incomplete
            resources = inv.resources,        -- [{id, quantity|null, known}]
            __order = { "known", "truncated", "resources" },
        },
        collectibles = {
            known = col.known,
            truncated = col.truncated,        -- true => budget cap hit, list partial
            incomplete = col.incomplete,      -- true => a read could not complete
            items = col.items,                -- [{guid, stage_id, item_id, got}]
            __order = { "known", "truncated", "incomplete", "items" },
        },
        -- player_presence: evidence only; readiness.in_gameplay stays nil and nothing gates on it.
        player_presence = {
            manager_resolved = presence.manager_resolved,
            fields = presence.fields,         -- [{name, state, declared_type, value_lua_type}]
            __order = { "manager_resolved", "fields" },
        },
        -- Optional sections below are opt-in: nil while disabled and the key is omitted. Schema ids
        -- are noted per section; evidence only, nothing gates on them.
        game_mode = game_mode,                -- nil(disabled) => key omitted
        -- acquisitions: schema "pragmata.acquisitions/2".
        acquisitions = acquisitions,          -- nil(disabled) => key omitted
        -- state_units: schema "pragmata.state_units/2" (read_sequence is this snapshot's sequence).
        state_units = state_units,            -- nil(disabled) => key omitted
        -- chapter_state: schema "pragmata.chapter_state/1" (~1 Hz; own read_sequence).
        chapter_state = chapter_state,        -- nil(disabled) => key omitted
        -- mission_state: schema "pragmata.mission_state/1" (~1 Hz; own read_sequence).
        mission_state = mission_state,        -- nil(disabled) => key omitted
        -- campaign_state: schema "pragmata.campaign_state/1" (~1 Hz; own read_sequence).
        campaign_state = campaign_state,      -- nil(disabled) => key omitted
        -- weapon_levels: schema "pragmata.weapon_levels/1" (~1 Hz).
        weapon_levels = weapon_levels,        -- nil(disabled) => key omitted
        -- checkpoints: schema "pragmata.checkpoints/1" (~1 Hz; own read_sequence).
        checkpoints = checkpoints,            -- nil(disabled) => key omitted
        -- enhance_levels: schema "pragmata.enhance_levels/1" (~1 Hz; own read_sequence).
        enhance_levels = enhance_levels,      -- nil(disabled) => key omitted
        -- warp_state: schema "pragmata.warp_state/1".
        warp_state = warp_state,              -- nil(disabled) => key omitted
        -- popup_capture: schema "pragmata.popup_capture/1".
        popup_capture = popup_capture,        -- nil(disabled) => key omitted
        -- weapon_pickups: schema "pragmata.weapon_pickups/1" (bridge/weapon_pickups.py).
        weapon_pickups = weapon_pickups,      -- nil(disabled) => key omitted
        -- boss_battle: schema "pragmata.boss_battle/1".
        boss_battle = boss_battle,            -- nil(disabled) => key omitted
        save_observer = save_obs,             -- nil(disabled) => key omitted
        -- reward_suppress: schema "pragmata.reward_suppress/1" (consumer tools/live_session.py).
        reward_suppress = reward_suppress,    -- nil(every kind off) => key omitted
        errors = errors,                     -- tag -> count (throttled)
    }
end

return M
