--
-- pragmata_ap.stamp_shop_icon_pass -- icon part passes: the full pass over the shown board, the quick path
-- with its deferred full pass, and the close of the club.
--

local core = require("pragmata_ap.stamp_shop_core")
local SM, IC, ICON, S, clock, ms = core.SM, core.IC, core.ICON, core.S, core.clock, core.ms
local nint, u32, singleton = core.nint, core.u32, core.singleton

-- One pass in the POST of setupItemInfo / changePhase (src "setup" | "phase"; ui = this call's ui5132), or from the
-- per-frame check (src "frame" = a board change / rescan, "deferred" = the debounced pass after quick passes).
-- Quick path: a setup / phase trigger on the board a full pass already did (same board id, same data table, a write
-- phase, the list not sliding, no rescan pending, armed, the per-frame hook armed) only re-checks every remembered
-- want (pattern / seq / uvs, a mismatch fixed + read back through frame_fix) and schedules one deferred full
-- pass; anything else = the full pass. Perf: timers per pass kind; the phase ring logs each changePhase POST.
function ICON.pass(ui, src)
    local I = S.icon
    local t0 = clock()
    local quick = IC.PERF_QUICK[src] ~= nil and ICON.quick_ok(ui)
    if quick then
        I.pass_mode = "quick"
        ICON.quick(ui)
        IC.tadd(IC.PERF_QUICK[src], t0)
    else
        ICON.full_pass(ui, src)
        if IC.PERF_FULL[src] ~= nil then IC.tadd(IC.PERF_FULL[src], t0) end
    end
    if src == "phase" then pcall(ICON.ring_note, ui, t0) end  -- its own pcall: a diagnostic never faults the part
end

-- one changePhase POST in the phase ring (bounded; oldest dropped)
function ICON.ring_note(ui, t0)
    local I = S.icon
    local ring = I.phase_ring
    local ph = nint(ICON.num(ui:get_field(S.ifld.phase)), -2147483648, 4294967295)
    local took = math.floor((clock() - t0) * 1000000 + 0.5) / 1000
    ring[#ring + 1] = { __order = IC.PHASE_ORDER, t = ms(clock()), ph = ph, mode = I.pass_mode, ms = took }
    if #ring > IC.PHASE_RING_CAP then table.remove(ring, 1) end
end

-- may this setup / phase trigger take the quick path? (see ICON.pass; reads two GUI fields at most)
function ICON.quick_ok(ui)
    local I = S.icon
    if IC.QUICK ~= true or I.state ~= "armed" or I.frame ~= "armed" or I.rescan then return false end
    if S.data == nil or S.data ~= I.quick_data or I.want_board == nil then return false end
    local ph = ICON.num(ui:get_field(S.ifld.phase))
    if ph == nil or IC.WRITE_PHASE[ph] ~= true then return false end
    if ui:get_field(S.ifld.list_out) == true then return false end
    return u32(ui:get_field(S.ifld.board_id)) == I.want_board
end

-- the quick path: every remembered cell and tier want re-checked (frame_cells / frame_tiers "all"), then the
-- deferred full pass scheduled (debounced). A fault (frame_fix) schedules nothing.
function ICON.quick(ui)
    local I = S.icon
    I.c.passes_quick = I.c.passes_quick + 1
    if I.want_keys[1] ~= nil and not ICON.frame_cells(ui, true) then return end
    if I.tier.keys[1] ~= nil then
        local tok, terr = pcall(ICON.frame_tiers, ui, true)
        if not tok then ICON.tier_error("quick_tiers", terr) end
    end
    if I.state ~= "armed" then return end
    local now = clock()
    if I.defer_first == nil or now < I.defer_first then I.defer_first = now end
    local due, cap = now + IC.DEFER_S, I.defer_first + IC.DEFER_MAX_S
    I.defer_due = due < cap and due or cap
end

-- one full pass over the shown board
function ICON.full_pass(ui, src)
    local I = S.icon
    local d = S.data
    I.defer_due, I.defer_first = nil, nil                -- any full pass clears a pending deferral
    I.quick_data = nil                                   -- set again only by a settled write-phase board pass below
    I.pass_mode = "no_data"
    -- nothing to do and nothing written: stay fully vanilla (the frame address cache too)
    if d == nil and not I.wrote then
        I.c.passes_no_data, I.ui_addr = I.c.passes_no_data + 1, nil
        return
    end
    local ph = nint(ICON.num(ui:get_field(S.ifld.phase)), -2147483648, 4294967295)
    if ph == IC.PHASE_CLOSE then I.ui_addr = nil end
    -- Phases 6 / 7 / 8: full pass (ListControl 6 shows the board too, so it is written, not only restored).
    -- Any other open phase (1..5, 9..20: SealUnlockCheck, StampAnim, BingoAnim, FirstGet, ...): restore only
    -- (a cell bought after its tint gets its vanilla look back during the stamp animation), and only after a write.
    -- The Close (21) puts the swapped Mod cells' own holders back.
    local board = ph ~= nil and IC.WRITE_PHASE[ph] == true
    ICON.clear_wants()                                    -- rebuilt below for the shown board (6 / 7 / 8 only)
    -- any other open phase may change the board (3 SealUnlockCheck, ...): the per-frame check then runs one fresh
    -- full pass once a write phase shows a settled board
    local open = ph ~= nil and ph >= IC.OPEN_MIN and ph <= IC.OPEN_MAX
    I.rescan = not board and open
    local close = ph == IC.PHASE_CLOSE and I.swap_n > 0
    if not board and (not (open or close) or not I.wrote) then
        I.c.passes_off_phase = I.c.passes_off_phase + 1
        I.pass_mode = "off_phase"
        return
    end
    local list, why = ICON.cells(ui:get_field(S.ifld.board_gui))
    if list == nil then I.c.list_errors = I.c.list_errors + 1; I.list_why = why; I.pass_mode = "list_error"; return end
    I.list_why = nil
    if board then I.c.passes = I.c.passes + 1 else I.c.passes_restore_only = I.c.passes_restore_only + 1 end
    if board then I.pass_n = I.pass_n + 1 end            -- the swap records seen in this pass carry it
    local sum = { __order = IC.PASS_ORDER, t = ms(clock()), src = src,
                  mode = board and "full" or (close and "close" or "restore_only"),
                  phase = ph, list_out = ui:get_field(S.ifld.list_out) == true, cells = 0, tiers = 0, write = 0,
                  keep = 0, restore = 0, skip = 0 }
    I.last_pass = sum
    I.pass_mode = sum.mode
    if board then
        I.want_board, I.pass_frame = u32(ui:get_field(S.ifld.board_id)), I.c.frames
        I.rescan = sum.list_out                           -- a sliding list may still hold the old board: again later
        I.quick_data = d                                  -- the quick path may follow on this board and this data
    end
    local mok, mgr = pcall(singleton, SM)
    if not mok then mgr = nil end
    local cells = {}
    for i, gi in ipairs(list) do
        if gi then
            local c = ICON.read_cell(gi, mgr, i - 1)
            if c ~= nil then cells[#cells + 1] = c end
        end
    end
    sum.cells = #cells
    I.c.cells = I.c.cells + #cells
    if close then                                        -- the swapped cells' and tiers' own holders back
        if ICON.close_swaps(cells, sum) then
            local tok, terr = pcall(ICON.tier_close, ui, sum)  -- a tier error never faults the cells
            if not tok then ICON.tier_error("tier_close", terr) end
        end
        return
    end
    local byp = {}                                       -- a holder per original path (swap_end; the tiers use it too)
    if I.swap_n > 0 then                                  -- a swapped element's own path on another cell (swap_end)
        for _, c in ipairs(cells) do
            if c.swap == nil and c.holder ~= nil and c.atlas ~= nil and byp[c.atlas] == nil then
                byp[c.atlas] = c.holder
            end
        end
        for _, c in ipairs(cells) do
            if c.swap ~= nil then c.back = byp[c.swap.path] end
        end
    end
    for _, c in ipairs(cells) do
        local act, cw, wp = core.icon_decide(c, d, I.wrote, I.sealed, I.other_mode == "swap", ICON.seq_ok())
        if (act == "target" and c.atlas ~= IC.ATLAS_Q) or cw == "other_atlas" then ICON.other_atlas(c.atlas) end
        if act == "target" then
            c.cls = cw
            if board then
                if not ICON.target(c, cw, wp, sum) then return end
            else
                if wp ~= nil then
                    sum.skip, I.c.write_deferred = sum.skip + 1, I.c.write_deferred + 1   -- written at 6 / 7 / 8
                else
                    sum.keep, I.c.already = sum.keep + 1, I.c.already + 1
                end
            end
        elseif act == "restore" then
            if not ICON.restore(c, cw, sum) then return end
        else
            sum.skip = sum.skip + 1
            local k = "skipped_" .. tostring(cw)
            if I.c[k] ~= nil then I.c[k] = I.c[k] + 1 end
        end
    end
    local tok, terr = pcall(ICON.tier_pass, ui, d, board, sum, mgr, byp)  -- the bingo tiers, in their
    if not tok then ICON.tier_error("tier_pass", terr) end  -- own pcall: the cells go on
    if board and I.swap_n > 0 then  -- a swapped element not on the shown board is dropped (our
        for k, rec in pairs(I.swap) do  -- ref goes; the game re-sets its holders itself)
            if rec.seen ~= I.pass_n then ICON.swap_drop(k, rec, "not_seen") end
        end
    end
end

-- the Close (21): every swapped Mod element (cells or tiers) in the list gets its own holder back (swap_end).
-- Returns false = faulted
function ICON.close_swaps(cells, sum)
    local I = S.icon
    for _, c in ipairs(cells) do
        if c.swap ~= nil then
            sum.restore = sum.restore + 1
            local ok, bad = ICON.swap_end(c, c.swap, "closed")
            if not ok and c.kind == "tier" then  -- a tier: only the tier part off
                ICON.tier_readback(c, bad, nil, sum)
                return false
            end
            if not ok then
                I.c.readback_fail = I.c.readback_fail + 1
                ICON.note(c, "readback_fail", bad, nil, sum)
                ICON.fault("readback_" .. bad, nil)
                return false
            end
            ICON.note(c, "swap_closed", nil, nil, sum)
        end
    end
    return true
end
