-- pragmata_ap.game_mode_observer: off-by-default, read-only diagnostic of raw game-mode and phase values.
-- Reads app.MainModeManager (IsInGamePlay, get_IsModeTransitionRequested(), get_InGameMode()) and the
-- InGameMode CurrentPhase and IsPlayable backing fields. Evidence only; nothing is gated on it.
-- observer.lua owns the enabled switch and calls build() only while the diagnostic is on.
-- Safety: every type and member is validated from engine metadata before any singleton or value read, and a
-- mismatch skips that read. Instances are reacquired every poll. A boolean is true, false or nil (unknown);
-- a thrown engine query is unknown, distinct from a clean nil singleton (absent).

local r = require("pragmata_ap.reflect")

local M = {}

-- Exact engine identifiers (names only).
local T_MAIN_MODE   = "app.MainModeManager"
local T_IN_GAME     = "app.InGameMode"
local T_BOOL        = "System.Boolean"
local T_INT32       = "System.Int32"

-- Field names for get_field(): the C# auto-property backing fields, not the CLR property names.
local F_IS_IN_GAMEPLAY = "<IsInGamePlay>k__BackingField"  -- Boolean on app.MainModeManager
local F_CURRENT_PHASE  = "<CurrentPhase>k__BackingField"  -- enum on app.InGameMode
local F_IS_PLAYABLE    = "<IsPlayable>k__BackingField"    -- Boolean on app.InGameMode
local F_ENUM_VALUE     = "value__"               -- Int32 backing on the enum type

local MN_TRANSITION = "get_IsModeTransitionRequested"   -- () -> System.Boolean
local MN_IN_GAME    = "get_InGameMode"                  -- () -> app.InGameMode

-- Phase enum identity: CurrentPhase's declared type must be this enum nested under app.InGameMode.
-- Both the dotted and the '+'-nested spelling of the full name are accepted.
local PHASE_SHORT     = "InGameModePhase"
local PHASE_FULL_DOT  = "app.InGameMode.InGameModePhase"
local PHASE_FULL_PLUS = "app.InGameMode+InGameModePhase"

local INT32_MIN = -2147483648
local INT32_MAX = 2147483647

-- ---------------------------------------------------------------------------
-- Metadata helpers. Declared metadata only: no field value is read, no engine behaviour invoked.
-- ---------------------------------------------------------------------------

local function get_field_desc(td, name)
    if td == nil then return nil end
    return r.safe(function() return td:get_field(name) end)
end

local function get_method_desc(td, name)
    if td == nil then return nil end
    return r.safe(function() return td:get_method(name) end)
end

-- Validate a field descriptor: name, declaring owner, non-static, non-literal and, when want_type is a
-- string, the declared type (validate_phase_enum checks the enum phase field's type instead).
-- Returns (descriptor, nil) or (nil, tag), tag one of absent/name/static/literal/owner/type. Reads no value.
local function validate_field(fld, want_name, want_owner, want_type)
    if fld == nil then return nil, "absent" end
    local nm = r.safe(function() return fld:get_name() end)
    if nm ~= want_name then return nil, "name" end
    local st = r.safe(function() return fld:is_static() end)
    if st ~= false then return nil, "static" end     -- unknown/nil/true => reject
    local lit = r.safe(function() return fld:is_literal() end)
    if lit ~= false then return nil, "literal" end   -- unknown/nil/true => reject
    local owner_td = r.safe(function() return fld:get_declaring_type() end)
    if r.type_full_name(owner_td) ~= want_owner then return nil, "owner" end
    if want_type ~= nil then
        local ftd = r.safe(function() return fld:get_type() end)
        if r.type_full_name(ftd) ~= want_type then return nil, "type" end
    end
    return fld, nil
end

-- Validate a zero-arg instance method descriptor: name, declaring owner, non-static, arity 0 and return type.
-- Returns (descriptor, nil) or (nil, tag), tag one of absent/name/static/arity/owner/return.
local function validate_zero_arg_method(md, want_name, want_owner, want_return)
    if md == nil then return nil, "absent" end
    local nm = r.safe(function() return md:get_name() end)
    if nm ~= want_name then return nil, "name" end
    local st = r.safe(function() return md:is_static() end)
    if st ~= false then return nil, "static" end     -- unknown/nil/true => reject
    local n = r.safe(function() return md:get_num_params() end)
    if n ~= 0 then return nil, "arity" end           -- unknown/nil/nonzero => reject
    local owner_td = r.safe(function() return md:get_declaring_type() end)
    if r.type_full_name(owner_td) ~= want_owner then return nil, "owner" end
    local rtd = r.safe(function() return md:get_return_type() end)
    if r.type_full_name(rtd) ~= want_return then return nil, "return" end
    return md, nil
end

-- Accept the enum full name only in a known spelling (dotted or '+'-nested).
local function phase_full_name_ok(full)
    return full == PHASE_FULL_DOT or full == PHASE_FULL_PLUS
end

-- Validate the CurrentPhase field's declared type: the InGameModePhase enum nested under app.InGameMode,
-- with a non-static, non-literal System.Int32 value__ field declared on the enum itself.
-- Returns (enum type-def, nil) or (nil, tag), where tag is absent/kind/full_name/short_name or
-- "value_" plus the validate_field tag. Tags never contain engine-supplied text.
local function validate_phase_enum(enum_td)
    if enum_td == nil then return nil, "absent" end
    if r.safe(function() return enum_td:is_enum() end) ~= true then return nil, "kind" end
    local full = r.type_full_name(enum_td)
    if not phase_full_name_ok(full) then return nil, "full_name" end
    local short = r.safe(function() return enum_td:get_name() end)
    if short ~= PHASE_SHORT then return nil, "short_name" end
    -- A nested type's full name must end with its short name and be strictly longer.
    if #full <= #short then return nil, "full_name" end
    if full:sub(#full - #short + 1) ~= short then return nil, "full_name" end
    local vfld = get_field_desc(enum_td, F_ENUM_VALUE)
    local vdesc, vtag = validate_field(vfld, F_ENUM_VALUE, full, T_INT32)
    if vdesc == nil then return nil, "value_" .. vtag end
    return enum_td, nil
end

-- ---------------------------------------------------------------------------
-- Strict value decoders.
-- ---------------------------------------------------------------------------

-- true and false are kept; anything else is unknown.
local function as_bool(v)
    if type(v) == "boolean" then return v end
    return nil
end

-- A finite signed-int32 Lua number; anything else is unknown.
local function as_int32(v)
    if type(v) ~= "number" then return nil end
    if v ~= v or v == math.huge or v == -math.huge then return nil end
    if math.floor(v) ~= v then return nil end
    if v < INT32_MIN or v > INT32_MAX then return nil end
    return v
end

-- Run an engine query, separating a thrown fault from a clean (possibly nil) return.
-- Returns (ok, value): ok=false when it raised, so a clean nil can be reported as absent.
local function try_query(fn)
    local boxed = r.safe(function() return { value = fn() } end)
    if boxed == nil then return false, nil end       -- raised => unknown
    return true, boxed.value
end

-- Report cell for type names: a non-string or a string over MAX_STR bytes is unknown, not clipped.
local MAX_STR = 160
local function clamp_str(s)
    if type(s) ~= "string" then return nil end
    if #s > MAX_STR then return nil end
    return s
end

-- ---------------------------------------------------------------------------
-- The one read entrypoint. Reacquires everything each poll and retains nothing.
-- ---------------------------------------------------------------------------
--
-- Returns a table (never nil) with the fixed schema:
--   { status = "ok"|"partial"|"unavailable", reason, manager_present, manager_type, is_in_gameplay,
--     is_mode_transition_requested, in_game_mode_present, in_game_mode_type,
--     current_phase, phase_type, is_playable, __order = {...} }
-- status "ok": all five expected reads produced a value. "partial": the manager resolved and at least one
-- value was read, some are unknown (good reads are kept). "unavailable": no value could be read.
-- reason is a compact machine tag for the dominant cause, or nil when status == "ok".
function M.build()
    local out = {
        status = "unavailable",
        reason = nil,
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

    -- --- Metadata first ----------------------------------------------------
    local mgr_td = r.td_raw(T_MAIN_MODE)
    if mgr_td == nil then
        out.reason = "manager_type_unresolved"
        return out
    end
    local in_game_td = r.td_raw(T_IN_GAME)
    if in_game_td == nil then
        out.reason = "in_game_mode_type_unresolved"
        return out
    end

    -- Validate all member descriptors and the phase enum before any singleton or value read.
    -- Each validator returns (descriptor|nil, failure-tag|nil); the tags feed the combined reason below.
    local is_gp_fld, gp_tag = validate_field(
        get_field_desc(mgr_td, F_IS_IN_GAMEPLAY),
        F_IS_IN_GAMEPLAY, T_MAIN_MODE, T_BOOL)
    local trans_md, transition_tag = validate_zero_arg_method(
        get_method_desc(mgr_td, MN_TRANSITION), MN_TRANSITION, T_MAIN_MODE, T_BOOL)
    local in_game_md, mode_tag = validate_zero_arg_method(
        get_method_desc(mgr_td, MN_IN_GAME), MN_IN_GAME, T_MAIN_MODE, T_IN_GAME)
    local playable_fld, playable_tag = validate_field(
        get_field_desc(in_game_td, F_IS_PLAYABLE),
        F_IS_PLAYABLE, T_IN_GAME, T_BOOL)

    local phase_fld, phase_tag = validate_field(
        get_field_desc(in_game_td, F_CURRENT_PHASE),
        F_CURRENT_PHASE, T_IN_GAME, nil)
    local phase_enum_td, enum_tag = nil, nil
    if phase_fld ~= nil then
        phase_enum_td, enum_tag = validate_phase_enum(
            r.safe(function() return phase_fld:get_type() end))
    end

    if is_gp_fld == nil or trans_md == nil or in_game_md == nil
            or playable_fld == nil or phase_fld == nil or phase_enum_td == nil then
        -- One "prefix:tag" token per failed member, in fixed order, so one session surfaces every defect.
        -- The enum token appears only when the phase field itself validated; otherwise it is not independent.
        local parts = {}
        if is_gp_fld == nil then parts[#parts + 1] = "gp:" .. gp_tag end
        if trans_md == nil then parts[#parts + 1] = "transition:" .. transition_tag end
        if in_game_md == nil then parts[#parts + 1] = "mode:" .. mode_tag end
        if playable_fld == nil then parts[#parts + 1] = "playable:" .. playable_tag end
        if phase_fld == nil then parts[#parts + 1] = "phase:" .. phase_tag end
        if enum_tag ~= nil then parts[#parts + 1] = "enum:" .. enum_tag end
        -- Keeps the string well under the 160-byte report-cell bound.
        out.reason = clamp_str("mdi=" .. table.concat(parts, ","))
        return out
    end

    -- --- Singleton acquisition (metadata fully validated) -------------------
    -- A clean nil singleton is absent (false); a thrown acquisition is unknown.
    local got, mgr = try_query(function() return sdk.get_managed_singleton(T_MAIN_MODE) end)
    if not got then
        out.reason = "manager_singleton_unreadable"
        return out
    end
    if mgr == nil then
        out.manager_present = false
        out.reason = "manager_singleton_unavailable"
        return out
    end

    -- The runtime type must be exactly the manager type before any read; a mismatch is unknown, not absence.
    local mgr_rt = r.type_full_name(r.type_of(mgr))
    if mgr_rt ~= T_MAIN_MODE then
        out.manager_present = nil
        out.reason = "manager_type_mismatch"
        return out
    end
    out.manager_present = true
    out.manager_type = clamp_str(mgr_rt)

    -- --- Manager scalars ----------------------------------------------------
    do
        local ok, v = try_query(function() return is_gp_fld:get_data(mgr) end)
        if ok then out.is_in_gameplay = as_bool(v) end
    end
    do
        local ok, v = try_query(function() return trans_md:call(mgr) end)
        if ok then out.is_mode_transition_requested = as_bool(v) end
    end

    -- --- InGameMode subobject ----------------------------------------------
    -- A clean nil is absent (false); a thrown call or a wrong runtime type is unknown, not absence.
    local in_game = nil
    do
        local ok, obj = try_query(function() return in_game_md:call(mgr) end)
        if ok then
            if obj == nil then
                out.in_game_mode_present = false
            else
                local rtn = r.type_full_name(r.type_of(obj))
                if rtn == T_IN_GAME then
                    in_game = obj
                    out.in_game_mode_present = true
                    out.in_game_mode_type = clamp_str(rtn)
                else
                    out.in_game_mode_present = nil
                end
            end
        end
    end

    -- InGameMode fields, only when the subobject is present; the manager scalars are kept regardless.
    if in_game ~= nil then
        do
            local ok, v = try_query(function() return phase_fld:get_data(in_game) end)
            if ok then out.current_phase = as_int32(v) end
            out.phase_type = clamp_str(r.type_full_name(phase_enum_td))
        end
        do
            local ok, v = try_query(function() return playable_fld:get_data(in_game) end)
            if ok then out.is_playable = as_bool(v) end
        end
    end

    -- --- Status and reason -------------------------------------------------
    local manager_scalars_ok = (out.is_in_gameplay ~= nil
        and out.is_mode_transition_requested ~= nil)
    local subobject_ok = (out.in_game_mode_present == true
        and out.current_phase ~= nil and out.is_playable ~= nil)
    if manager_scalars_ok and subobject_ok then
        out.status = "ok"
        out.reason = nil
    else
        out.status = "partial"
        if out.in_game_mode_present ~= true then
            out.reason = "in_game_mode_unavailable"
        elseif out.current_phase == nil or out.is_playable == nil then
            out.reason = "in_game_mode_fields_unreadable"
        else
            out.reason = "manager_scalars_unreadable"
        end
    end
    return out
end

return M
