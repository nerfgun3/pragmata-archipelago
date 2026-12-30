-- pragmata_ap.outfit_unlock: off-by-default 'unlock all outfits at start' (entry flag
-- OUTFIT_UNLOCK_ENABLED). Loading this module performs no SDK call.
--
-- What: once the game has been in play (game_mode: is_in_gameplay, current_phase InGamePlay
--   = 20, is_playable) for SETTLE_S, make one pass: for each of the 16 non-default, non-DLC
--   outfit ids, StateManager.findUnit(id) and, if (bits & 1) == 0 (Has bit), write that
--   unit's StateBits field to bits | 7 (only the low three bits change; nothing is ever
--   cleared). A unit with Has set (7, or 3 after the game cleared New on viewing) is only
--   counted, so the pass is idempotent and never re-flags New. The pass is re-armed only when
--   the game leaves InGamePlay (load / title), because a load restores the units from the
--   save, so an unsaved write is dropped by a reload and re-applied at the next gameplay entry.
-- Never calls ui5132.purchase, InGameShopManager, GuiManager / addConsecutiveFirstGet,
--   Unit.set_StateBits (a field facade), registerState or any save method; no hooks.
--   Persistence: the units are slot save data, so the write is kept only by the player's next
--   Shelter / Auto save.
--
-- Why a plain field write is enough: the game's own purchase code stores the bits directly
--   ([unit+0x14] |= 1, then |= 5) after StateManager.findUnit(id), with no setter and no GUI
--   call; findUnit reads the SaveData.Units element the observer also reads. StateBits is a
--   System.UInt32 declared by the Unit type at object offset 0x14, Hash at 0x10. The popup
--   queue (addConsecutiveFirstGet) has only shop GUI code as direct callers, so this write is
--   not expected to queue a first-get popup.
-- Bit positions of app.StateManager.Bit: Has=0, Opened=1, New=2, Updated=3, ... Acquired=7.
--   7 = Has|Opened|New is the value a purchase produces; defaults read 3 = Has|Opened, so a
--   'New' badge may show. The 4 UseSystemSave outfits (group 'system_save') may also be
--   tracked in the system save.
-- Output: observer.json block `outfit_unlock` (schema pragmata.outfit_unlock/1). Plain data
--   only.

local M = {}

local SCHEMA     = "pragmata.outfit_unlock/1"
local OWNED      = 7            -- low bits Has|Opened|New
local SETTLE_S   = 2.0          -- s of continuous play before a pass
local MAX_PASSES = 32           -- per boot (one per gameplay entry)
local RING_CAP   = 64
local MAX_ERR    = 120
local U32        = 4294967295
local PHASE_PLAY = 20           -- InGameModePhase.InGamePlay
local SM, UNIT   = "app.StateManager", "app.StateManager.Unit"
-- The pin is the code pointer of findUnit on the supported game build.
local FIND       = { sig = "findUnit(System.UInt32)", name = "findUnit", pin = 0x144F138F0 }
-- REField:get_offset_from_base() = TDB offset + 0x10 object header; StateBits at 0x14 is the
-- slot the game's purchase code writes.
local FIELDS     = { { key = "hash", name = "Hash", offset = 0x10 },
                     { key = "bits", name = "StateBits", offset = 0x14 } }

-- { id, name, group }: 6 Stamp cells, 6 Stamp bingos, 2 st72_100 props, 2 of unknown source (both UseSystemSave)
local TARGETS = {
    { 1702177636, "Exolayer", "stamp" }, { 651387388, "Exolayer Type-B", "stamp" },
    { 4030313727, "Astro Classic", "stamp" }, { 796234850, "Shadow Walker", "stamp" },
    { 2204596778, "Lunar Black", "stamp" }, { 1094426585, "Shadow Executor", "stamp" },
    { 4213906486, "Legion Zero", "stamp" }, { 197104135, "Legion Zero Type-B", "stamp" },
    { 4178036051, "Star Lily", "stamp" }, { 2488109035, "Lunar White", "stamp" },
    { 2031087275, "Lunar Aqua", "stamp" }, { 528609883, "Heartbeat", "stamp" },
    { 2422995780, "Obsidia", "system_save" }, { 972751114, "Black Neon", "system_save" },
    { 1111306977, "Astro Classic Type-B", "system_save" }, { 1153213744, "Pink Pop", "system_save" },
}
-- never touched: 3 defaults (already owned) + 10 DLC (entitlement-gated)
local EXCLUDED = { 636998465, 786712773, 4275720099,
    3369865997, 2983268290, 4041421592, 2339518811, 417316396, 3546375056, 2692623705, 1341556643, 986927940,
    2174125206 }

local COUNTS = { "written", "owned", "skipped", "failed" }
local EVENT_ORDER = { "seq", "t", "pass", "id", "name", "group", "action", "old_bits", "new_bits" }
local PASS_ORDER = { "pass", "t", "mode", "targets", "written", "owned", "skipped", "failed" }
local BLOCK_ORDER = { "schema", "enabled", "include_system_save", "state", "blocker", "boot_id", "code_pointer",
                      "owned_mask", "targets", "excluded", "passes", "capped", "waiting", "last_pass", "totals",
                      "persistence", "last_error", "next_seq", "truncated", "events" }

local S = { enabled = false, sys = true, state = "off", blocker = nil, attempted = false, sdk = nil,
            find = nil, fld = nil, code_pointer = nil, done = false, ready_since = nil, passes = 0, capped = false,
            waiting = nil, last_pass = nil, totals = {}, last_error = nil, seq = 0, truncated = false, ring = {} }
for _, k in ipairs(COUNTS) do S.totals[k] = 0 end

local function clock() local ok, t = pcall(os.clock); return (ok and type(t) == "number") and t or 0 end
local function short(where, e)
    local ok, s = pcall(function()
        return string.sub((string.gsub(where .. ": " .. tostring(e), "[%c\127]", " ")), 1, MAX_ERR)
    end)
    return ok and s or where
end
local function uint(v)
    if type(v) ~= "number" or v ~= v or v < 0 or v > U32 or v ~= math.floor(v) then return nil end
    return v
end
local function full_name(td)
    if td == nil then return nil end
    local ok, n = pcall(function() return td:get_full_name() end)
    return ok and n or nil
end

function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.enabled = opts.enabled == true
    S.sys = opts.include_system_save ~= false
    if S.enabled and S.state == "off" then S.state = "pending" end
    return S.enabled
end
function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

local function fail(code) error({ code = code }, 0) end

-- Field guard: exact name, declaring type, System.UInt32, instance, non-literal, expected offset. Returns REField.
local function field(utd, spec)
    local f = utd:get_field(spec.name)
    if f == nil or f:get_name() ~= spec.name or full_name(f:get_declaring_type()) ~= UNIT
            or full_name(f:get_type()) ~= "System.UInt32" or f:is_static() ~= false or f:is_literal() ~= false
            or f:get_offset_from_base() ~= spec.offset then
        fail("field_" .. spec.name)
    end
    return f
end

-- Method guard: findUnit(System.UInt32) -> app.StateManager.Unit, instance, declared by
-- app.StateManager, code pointer non-zero and equal to the pin (another build: no pass).
local function method(sdk_, smtd)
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

-- deps = { sdk = <sdk> }. One-shot metadata verification (no instance, no call); never retried.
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
        for _, spec in ipairs(FIELDS) do fld[spec.key] = field(utd, spec) end
        local smtd = sdk_.find_type_definition(SM)
        if full_name(smtd) ~= SM then fail("manager_type") end
        S.find = method(sdk_, smtd)
        S.fld, S.sdk = fld, sdk_
    end)
    if ok then
        S.state, S.blocker = "armed", nil
    else
        S.state, S.find, S.fld = "failed", nil, nil
        if type(e) == "table" and type(e.code) == "string" then
            S.blocker = e.code
        else
            S.blocker, S.last_error = "verify_error", short("install", e)
        end
    end
    return S.state
end

local function emit(pass, t, target, action, old, new)
    local ev = { __order = EVENT_ORDER, seq = S.seq, t = t, pass = pass, id = target[1], name = target[2],
                 group = target[3], action = action, old_bits = old, new_bits = new }
    S.seq = S.seq + 1
    S.ring[#S.ring + 1] = ev
    if #S.ring > RING_CAP then table.remove(S.ring, 1); S.truncated = true end
end

-- One unit. Returns action, old_bits, new_bits. The only write in this module is the set_field below.
local function one(mgr, id)
    local u = S.find:call(mgr, id)
    if u == nil then return "absent" end
    if full_name(u:get_type_definition()) ~= UNIT then return "type_mismatch" end
    if uint(S.fld.hash:get_data(u)) ~= id then return "hash_mismatch" end
    local bits = uint(S.fld.bits:get_data(u))
    if bits == nil then return "bits_unreadable" end
    local low = bits % 8
    if low % 2 == 1 then return "owned", bits end   -- Has bit (1); the game clears New after viewing (3)
    local new = bits - low + OWNED            -- = bits | 7
    u:set_field("StateBits", new)
    local back = uint(S.fld.bits:get_data(u))
    if back ~= new then return "write_unconfirmed", bits, back end
    return "written", bits, new
end

local function run_pass(t)
    local mgr = S.sdk.get_managed_singleton(SM)
    if mgr == nil or full_name(mgr:get_type_definition()) ~= SM then return false, "no_manager" end
    S.passes = S.passes + 1
    local res = { __order = PASS_ORDER, pass = S.passes, t = t, mode = "write", targets = 0 }
    for _, k in ipairs(COUNTS) do res[k] = 0 end
    for _, target in ipairs(TARGETS) do
        if S.sys or target[3] ~= "system_save" then
            res.targets = res.targets + 1
            local ok, action, old, new = pcall(one, mgr, target[1])
            if not ok then
                S.last_error = short("unit " .. tostring(target[1]), action)
                action, old, new = "error", nil, nil
            end
            local k = (action == "written" or action == "owned") and action
                or ((action == "write_unconfirmed" or action == "error") and "failed" or "skipped")
            res[k] = res[k] + 1
            S.totals[k] = S.totals[k] + 1
            if action ~= "owned" then emit(S.passes, t, target, action, old, new) end
        end
    end
    S.last_pass = res
    return true
end

-- Frame-driven (<= observer poll rate). gm = this poll's snapshot game_mode block (nil when unavailable).
function M.poll(gm)
    if not S.enabled or S.state ~= "armed" then return S.state end
    local ok, e = pcall(function()
        local t = clock()
        local entered = type(gm) == "table" and gm.is_in_gameplay == true and gm.current_phase == PHASE_PLAY
        if not entered then S.done, S.ready_since = false, nil; return end   -- load / title: re-arm
        if S.done then return end
        if gm.is_playable ~= true then S.ready_since = nil; return end
        if S.ready_since == nil or t < S.ready_since then S.ready_since = t; return end
        if t - S.ready_since < SETTLE_S then return end
        if S.passes >= MAX_PASSES then S.done, S.capped = true, true; return end
        local ran, why = run_pass(t)
        if ran then S.done, S.waiting = true, nil else S.waiting, S.ready_since = why, t end   -- retry after SETTLE_S
    end)
    if not ok then S.last_error = short("poll", e) end
    return S.state
end

function M.block(boot_id)
    if not S.enabled then return nil end
    local events = {}
    for i, ev in ipairs(S.ring) do events[i] = ev end
    local totals = { __order = COUNTS }
    for _, k in ipairs(COUNTS) do totals[k] = S.totals[k] end
    local n = 0
    for _, target in ipairs(TARGETS) do if S.sys or target[3] ~= "system_save" then n = n + 1 end end
    return { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, include_system_save = S.sys,
             state = S.state, blocker = S.blocker, boot_id = type(boot_id) == "string" and boot_id or nil,
             code_pointer = S.code_pointer, owned_mask = OWNED, targets = n, excluded = #EXCLUDED + (#TARGETS - n),
             passes = S.passes, capped = S.capped, waiting = S.waiting, last_pass = S.last_pass, totals = totals,
             persistence = "next Shelter/Auto save", last_error = S.last_error, next_seq = S.seq,
             truncated = S.truncated,
             events = events }
end

M._internals = { TARGETS = TARGETS, EXCLUDED = EXCLUDED, OWNED = OWNED, FIND = FIND, FIELDS = FIELDS,
                 SETTLE_S = SETTLE_S }

return M
