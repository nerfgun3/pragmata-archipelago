--
-- pragmata_ap.stamp_shop_icon -- installs the icon part (verifies and hooks setupItemInfo, changePhase and the
-- per-frame methods) and builds the observer sub-block `icon`.
--

local core = require("pragmata_ap.stamp_shop_core")
local IC, ICON, THUMB, SPECS, S, storage = core.IC, core.ICON, core.THUMB, core.SPECS, core.S, core.storage
local fail, code_of, verify_method, verify_field, verify_unit_fields =
    core.fail, core.code_of, core.verify_method, core.verify_field, core.verify_unit_fields

-- PRE keeps this call's ui5132 (per-invocation hook storage; only with data or after a write), POST runs the pass.
-- Pass-through always: CALL_ORIGINAL, the return value unchanged.
function ICON.hook_pair(src)
    local slot = "ssp_ic_" .. src
    local function pre(args)
        if ICON.active() then
            local ok, err = pcall(function()
                local st = storage()
                if st == nil then return end
                st[slot] = nil  -- never a slot left by an earlier call
                if S.data ~= nil or S.icon.wrote then st[slot] = S.sdk.to_managed_object(args[2])
                else S.icon.c.passes_no_data = S.icon.c.passes_no_data + 1 end   -- no data: not even a GUI read
            end)
            if not ok then ICON.fault("pre_" .. src, err) end
        end
        return S.co
    end
    local function post(retval)
        if not ICON.active() then return retval end
        local st = storage()
        local ui = st ~= nil and st[slot] or nil
        if ui == nil then return retval end
        st[slot] = nil
        local ok, err = pcall(ICON.pass, ui, src)
        if not ok then ICON.fault("pass_" .. src, err) end
        return retval
    end
    return pre, post
end

-- the swapped Mod elements (plain copies: the kept holders are never encoded) + the swap state
function ICON.swap_block()
    local I = S.icon
    local rows = {}
    for _, r in pairs(I.swap) do
        rows[#rows + 1] = { __order = IC.SWAP_ORDER, shop = r.shop, li = r.li, kind = r.kind, cls = r.cls,
                            path = r.path, seq = r.seq, pat = r.pat, held = r.held, t = r.t, how = "swapped" }
    end
    table.sort(rows, function(a, b)  -- the cells (kind nil) first, then the tiers; by list index
        if (a.kind or "") ~= (b.kind or "") then return (a.kind or "") < (b.kind or "") end
        return a.li < b.li
    end)
    local st = "off"
    if I.other_mode == "swap" then
        if S.imd.set_uvs == nil then st = "unverified"
        elseif I.qh == false then st = "no_holder"
        else st = I.qh and "armed" or "pending" end
    end
    return st, rows
end

function ICON.block()
    local I = S.icon
    if not S.want_icon then return { __order = { "state" }, state = I.state } end
    local counters = { __order = IC.COUNTERS }
    for _, n in ipairs(IC.COUNTERS) do counters[n] = I.c[n] end
    local ring = {}
    for i, e in ipairs(I.ring) do ring[i] = e end
    local swap, swapped = ICON.swap_block()
    local pring = {}
    for i, e in ipairs(I.phase_ring) do pring[i] = e end
    local atlases = { __object = true }
    for k, v in pairs(I.atlases) do atlases[k] = v end
    return { __order = IC.BLOCK_ORDER, state = I.state, why = I.why, sealed = I.sealed,
             other_atlas_mode = I.other_mode, frame = I.frame, frame_why = I.frame_why,
             wrote = I.wrote, swap = swap, swap_why = I.swap_why or I.qh_why,
             swapped = swapped, swap_last = I.swap_last, seq = ICON.seq_state(), seq_why = I.seq_why,
             tiers = ICON.tier_block(), thumb = ICON.thumb_block(), phase_ring = pring,
             list_why = I.list_why,
             other_atlases = atlases, counters = counters, last_pass = I.last_pass, last_error = I.last_error,
             next_seq = I.seq, truncated = I.truncated, decisions = ring }
end

-- icon part: the write set (2 pass hooks, pattern / sequence / atlas getters, the pattern setter, findUnit, unit + GUI
-- fields) is required. Optional groups: UVS (the Mod swap; failure = Mod cells vanilla, swap_why), FRAME (the
-- per-frame re-check; failure = the two passes only), STATE (the sealed cells' play state), the bingo tiers and
-- THUMB (each its own piece).
local function install_icon(sdk_)
    local I = S.icon
    local md, f = {}, {}
    for _, k in ipairs(IC.WRITE_KEYS) do md[k] = verify_method(sdk_, SPECS[k]) end
    local uf = verify_unit_fields(sdk_)
    for _, k in ipairs(IC.FIELD_KEYS) do f[k] = verify_field(sdk_, k) end
    local function group(keys)
        return pcall(function()
            local o = {}
            for _, k in ipairs(keys) do o[k] = verify_method(sdk_, SPECS[k]) end
            return o
        end)
    end
    local cok, cmd = group(IC.STATE_KEYS)
    local fok, fmd = group(IC.FRAME_KEYS)
    local T = I.tier                                     -- the bingo tiers (optional: else the cells alone, tiers why)
    T.ok, T.why = false, nil
    if T.want then
        local tok, tf = pcall(function()
            local o = {}
            for _, k in ipairs(IC.TIER_FIELDS) do o[k] = verify_field(sdk_, k) end
            return o
        end)
        if tok then
            for k, n in pairs(tf) do f[k] = n end
            T.ok = true
        else
            T.why = code_of(tf)
        end
    end
    S.imd, S.iufld, S.ifld = md, uf, f
    if I.other_mode == "swap" then                       -- the Mod swap (optional: else Mod cells stay vanilla)
        local uok, umd = group(IC.UVS_KEYS)
        if uok then for k, m in pairs(umd) do S.imd[k] = m end else I.swap_why = code_of(umd) end
        -- set_UVSequenceNo (nopin, optional): a swap from a non-0 UV sequence (else that element stays skipped,
        -- "other_sequence"; no fault)
        if uok then
            local qok, qmd = group(IC.SEQ_KEYS)
            if qok then for k, m in pairs(qmd) do S.imd[k] = m end else I.seq_why = code_of(qmd) end
        else
            I.seq_why = "swap_unavailable"
        end
    end
    if cok then S.imd.ctl_state = cmd.ctl_state end     -- without it a cell with a seal id counts as sealed
    local sp, sq = ICON.hook_pair("setup")
    if not pcall(sdk_.hook, md.ic_setup, sp, sq) then fail("hook_failed_ic_setup") end
    local pp, pq = ICON.hook_pair("phase")
    if not pcall(sdk_.hook, md.ic_phase, pp, pq) then fail("hook_failed_ic_phase") end
    if not fok then
        I.frame, I.frame_why = "unverified", code_of(fmd)
    elseif not pcall(sdk_.hook, fmd.ic_board, ICON.fpre, ICON.fpost) then
        I.frame, I.frame_why = "hook_failed", "ic_board"
    else
        I.frame = "armed"
        if not pcall(sdk_.hook, fmd.ic_bonus, ICON.fpre, ICON.fpost) then I.frame_why = "hook_failed_ic_bonus" end
    end
    local TH = I.thumb  -- detail-panel picture (optional, last: only this piece fails)
    TH.ok, TH.why = false, nil
    if TH.want then
        local tok, terr = pcall(function()
            if type(sdk_.to_ptr) ~= "function" then fail("to_ptr_unavailable") end   -- the arg rewrite
            local tm, tf = {}, {}
            for _, k in ipairs(IC.THUMB_KEYS) do tm[k] = verify_method(sdk_, SPECS[k]) end
            for _, k in ipairs(IC.THUMB_FIELDS) do tf[k] = verify_field(sdk_, k) end
            -- the setup(UInt32, Boolean) hook is the display part's; without it this piece hooks it itself
            local setup = nil
            if S.display ~= "armed" then setup = verify_method(sdk_, SPECS.info_setup) end
            for k, m in pairs(tm) do S.imd[k] = m end
            for k, n in pairs(tf) do S.ifld[k] = n end
            if not pcall(sdk_.hook, tm.thumb_upd, THUMB.hpre, THUMB.hpost) then fail("hook_failed_thumb_upd") end
            if setup ~= nil and not pcall(sdk_.hook, setup, core.ds_pre, core.ds_post) then
                fail("hook_failed_info_setup")
            end
        end)
        if tok then TH.ok = true else TH.why = code_of(terr) end
    end
end

core.install_icon = install_icon
