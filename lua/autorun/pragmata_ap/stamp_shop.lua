--
-- pragmata_ap.stamp_shop -- coordinator of the Stamp Club shop feature (progression reserve, shop text
-- display, "?" icons). Loads the stamp_shop_* modules in dependency order, installs the hooks once and
-- exposes configure / try_install / poll / block / status to the entry.
--

local core = require("pragmata_ap.stamp_shop_core")

-- Loaded in dependency order: each module only uses the core table and the tables it shares.
require("pragmata_ap.stamp_shop_specs")
require("pragmata_ap.stamp_shop_file")
require("pragmata_ap.stamp_shop_reserve")
require("pragmata_ap.stamp_shop_icon_base")
require("pragmata_ap.stamp_shop_icon_swap")
require("pragmata_ap.stamp_shop_icon_pass")
require("pragmata_ap.stamp_shop_tiers")
require("pragmata_ap.stamp_shop_icon_frame")
require("pragmata_ap.stamp_shop_thumb")
require("pragmata_ap.stamp_shop_icon")

local M = {}
local SCHEMA, FILE_PATH, FILE_MAX_AGE, COIN_ID, TOAST_GAP, IC =
    core.SCHEMA, core.FILE_PATH, core.FILE_MAX_AGE, core.COIN_ID, core.TOAST_GAP, core.IC
local ICON, SPECS, FIELDS, CELL_IDS, TIER_IDS, COUNTERS =
    core.ICON, core.SPECS, core.FIELDS, core.CELL_IDS, core.TIER_IDS, core.COUNTERS
local BLOCK_ORDER, FILE_ORDER, RNOW_ORDER, S, clock, ms =
    core.BLOCK_ORDER, core.FILE_ORDER, core.RNOW_ORDER, core.S, core.clock, core.ms
local emit, clean, code_of = core.emit, core.clean, core.code_of

-- Re-exports for the tests: the same functions as core.*, which the modules call directly.
M.texts = core.texts
M.reason_text = core.reason_text
M.parse = core.parse
M.reserve_of = core.reserve_of
M.decide = core.decide
M.icon_decide = core.icon_decide
M.tier_decide = core.tier_decide
M.thumb_decide = core.thumb_decide

-- ---------------------------------------------------------------------------
-- Configuration
-- ---------------------------------------------------------------------------
-- opts = { enabled, reserve, display, icon } (strict booleans). enabled without a part = off.
-- Optional color / color_header: class color tags are on unless set to false (color = false: none;
-- color_header = false: the body class word only). Applies to file content parsed afterwards.
-- Optional icon_sealed = false: sealed cells stay vanilla (default: treated like unbought cells).
-- Optional icon_other_atlas = "swap" (default: Mod cells get the "?" holder swap) | "skip" (vanilla).
-- Optional icon_tiers = false: the bingo tier icons stay vanilla (default on with the icon part).
-- Optional icon_thumb = false: the detail-panel picture stays vanilla (default on with the icon part).
function M.configure(opts)
    opts = type(opts) == "table" and opts or {}
    S.color = { header = opts.color ~= false and opts.color_header ~= false, body = opts.color ~= false }
    S.want_reserve, S.want_display, S.want_icon = opts.reserve == true, opts.display == true, opts.icon == true
    S.enabled = opts.enabled == true and (S.want_reserve or S.want_display or S.want_icon)
    S.icon.sealed = opts.icon_sealed ~= false
    S.icon.tier.want = opts.icon_tiers ~= false
    S.icon.thumb.want = opts.icon_thumb ~= false
    local om = opts.icon_other_atlas                     -- cells on another atlas (Mod icons)
    S.icon.other_mode = (type(om) == "string" and IC.OTHER_MODES[om]) and om or "swap"
    if not S.attempted then
        S.reserve = (S.enabled and S.want_reserve) and "pending" or "off"
        S.display = (S.enabled and S.want_display) and "pending" or "off"
        S.icon.state = (S.enabled and S.want_icon) and "pending" or "off"
        S.icon.tier.state = (S.enabled and S.want_icon and S.icon.tier.want) and "pending" or "off"
        S.icon.thumb.state = (S.enabled and S.want_icon and S.icon.thumb.want) and "pending" or "off"
    end
    return S.enabled
end

function M.enabled() return S.enabled end
function M.install_attempted() return S.attempted end

M.clean = clean

function M.poll()
    if not S.enabled then return end
    local t0 = clock()
    IC.poll_run(t0)
    IC.tadd("poll", t0)  -- a poll that returns at once counts too (the entry's rate)
end

-- deps = { sdk, thread }.
function M.try_install(deps)
    if not S.enabled or S.attempted then return M.status() end
    S.attempted = true
    local sdk_ = type(deps) == "table" and deps.sdk or nil
    local th = type(deps) == "table" and deps.thread or nil
    local why = nil
    if type(sdk_) ~= "table" or type(sdk_.hook) ~= "function" or type(sdk_.to_int64) ~= "function"
            or type(sdk_.to_managed_object) ~= "function" or type(sdk_.find_type_definition) ~= "function"
            or type(sdk_.get_managed_singleton) ~= "function" or type(sdk_.PreHookResult) ~= "table"
            or sdk_.PreHookResult.CALL_ORIGINAL == nil then
        why = "sdk_unavailable"
    elseif type(th) ~= "table" or type(th.get_hook_storage) ~= "function" then
        why = "hook_storage_unavailable"
    end
    if why ~= nil then
        if S.want_reserve then S.reserve, S.reserve_why = "unverified", why end
        if S.want_display then S.display, S.display_why = "unverified", why end
        if S.want_icon then S.icon.state, S.icon.why = "unverified", why end
        if S.want_icon and S.icon.tier.want then S.icon.tier.state, S.icon.tier.why = "unverified", why end
        if S.want_icon and S.icon.thumb.want then S.icon.thumb.state, S.icon.thumb.why = "unverified", why end
        emit({ kind = "install", reason = why })
        return M.status()
    end
    S.sdk, S.thread, S.co = sdk_, th, sdk_.PreHookResult.CALL_ORIGINAL
    if S.want_reserve then
        local ok, e = pcall(core.install_reserve, sdk_)
        if ok then S.reserve, S.reserve_why = "armed", nil else S.reserve, S.reserve_why = "unverified", code_of(e) end
        emit({ kind = "install", decision = "reserve", reason = S.reserve_why or S.reserve })
    end
    if S.want_display then
        local ok, e = pcall(core.install_display, sdk_)
        if ok then S.display, S.display_why = "armed", nil else S.display, S.display_why = "unverified", code_of(e) end
        emit({ kind = "install", decision = "display", reason = S.display_why or S.display })
    end
    if S.want_icon then
        local I = S.icon
        local ok, e = pcall(core.install_icon, sdk_)
        if ok then I.state, I.why = "armed", nil
        else I.state, I.why = "unverified", code_of(e) end
        local T = I.tier  -- tier icons: only with the icon part and their own fields
        if not T.want then T.state, T.why = "off", nil
        elseif ok and T.ok then T.state, T.why = I.state, nil
        else T.state, T.why = "unverified", T.why or I.why end
        emit({ kind = "install", decision = "icon", reason = I.why or I.state })
        if T.want then emit({ kind = "install", decision = "icon_tiers", reason = T.why or T.state }) end
        local TH = I.thumb  -- detail-panel picture: only with the icon part and its own group
        if not TH.want then TH.state, TH.why = "off", nil
        elseif ok and TH.ok then TH.state, TH.why = I.state, nil
        else TH.state, TH.why = "unverified", TH.why or I.why end
        if TH.want then emit({ kind = "install", decision = "icon_thumb", reason = TH.why or TH.state }) end
    end
    return M.status()
end

-- ---------------------------------------------------------------------------
-- Output
-- ---------------------------------------------------------------------------
function M.block(boot_id)
    if not S.enabled then return nil end
    local t0 = clock()
    local events = {}
    for i, e in ipairs(S.ring) do events[i] = e end
    local counters = { __order = COUNTERS }
    for _, n in ipairs(COUNTERS) do counters[n] = S.counters[n] end
    local pins = { __object = true }
    for k, v in pairs(S.pins) do pins[k] = v end
    local d, file = S.data, nil
    if d ~= nil then
        file = { __order = FILE_ORDER, slot = d.slot, seed = d.seed, written_at = S.file_written, coins_found = d.coins,
                 entries = d.n, cells = #d.cells, tiers = #d.tiers, refused = d.refused,
                 scout_complete = d.scout_complete, with_text = d.with_text }
    end
    local r, rnow = S.R, nil
    if r ~= nil then
        rnow = { __order = RNOW_ORDER, reserve = r.n, coins_found = r.coins,
                 first = r.first ~= nil and r.first.shop or nil, first_rank = r.first ~= nil and r.first.rank or nil,
                 first_kind = r.first ~= nil and r.first.kind or nil, unit_reads = r.reads, unit_missing = r.missing,
                 t = r.t ~= nil and ms(r.t) or nil }
    end
    local color = S.color.header and "header_body" or (S.color.body and "body" or "off")
    local blk = { __order = BLOCK_ORDER, schema = SCHEMA, enabled = true, reserve = S.reserve,
             reserve_why = S.reserve_why, leak_hook = S.leak_hook, display = S.display, display_why = S.display_why,
             color = color, boot_id = type(boot_id) == "string" and boot_id or nil, pins = pins,
             file_error = S.file_error,
             file = file, reserve_now = rnow, held = S.held, counters = counters, last_refusal = S.last_refusal,
             last_display = S.last_display, perf = IC.perf_block(), icon = ICON.block(), last_error = S.last_error,
             next_seq = S.seq, truncated = S.truncated, events = events }
    IC.tadd("block", t0)                                 -- the build; the next block shows it
    return blk
end

function M.status()
    return { enabled = S.enabled, reserve = S.reserve, display = S.display,
             icon = S.icon.state, attempted = S.attempted, file_error = S.file_error, last_error = S.last_error }
end

M._internals = {
    SCHEMA = SCHEMA, FILE_PATH = FILE_PATH, SPECS = SPECS, FIELDS = FIELDS, CELL_IDS = CELL_IDS, TIER_IDS = TIER_IDS,
    COIN_ID = COIN_ID, FILE_MAX_AGE = FILE_MAX_AGE, TOAST_GAP = TOAST_GAP, IC = IC, ICON = ICON,
    env = function(e) S.env = type(e) == "table" and e or {} end,
    state = function() return S end,
}

return M
