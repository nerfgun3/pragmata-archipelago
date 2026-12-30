--
-- pragmata_ap.stamp_shop_icon_frame -- the per-frame check (POST of updateBoard / updateBonus) that re-applies
-- the remembered icon state. Runs at UI frame rate: no table is built unless a fix is written.
--

local core = require("pragmata_ap.stamp_shop_core")
local UI, IC, ICON, S, clock, ms = core.UI, core.IC, core.ICON, core.S, core.clock, core.ms
local u32, storage = core.u32, core.storage

-- The per-frame tier check (ICON.frame; no allocation unless a fix is written): one remembered tier's forced
-- pattern and swapped holder per call (round robin, T.rr), or with `all` (the quick path) every remembered tier.
-- Called in its own pcall. Returns false = stopped (a mismatch: the tier part off).
function ICON.frame_tiers(ui, all)
    local I, T = S.icon, S.icon.tier
    local bg = ui:get_field(S.ifld.bonus_gui)
    if bg == nil then return true end
    local lc = bg:get_field(S.ifld.bonus_list)
    if lc == nil then return true end
    local l = lc:get_field(IC.INFO_LIST)
    if l == nil then return true end
    local items, n = l:get_field("_items"), ICON.num(l:get_field("_size"))
    if items == nil or type(n) ~= "number" then return true end
    local keys = T.keys
    local first, last = 1, #keys
    if not all then
        if last == 0 then return true end
        T.rr = T.rr % last + 1
        first, last = T.rr, T.rr
    end
    for k = first, last do
        local li = keys[k]
        local w = T.w[li]
        if w ~= nil and li < n then
            local inf = items:get_element(li)
            local tid = inf ~= nil and u32(inf:get_field(S.ifld.tier_target)) or nil
            if tid ~= nil and tid ~= w.shop and I.c.frames - I.pass_frame >= IC.RESCAN_GAP then
                I.rescan = true                           -- the list changed under the wants: rescan next frame
            end
            if tid ~= nil and tid == w.shop then
                local tex = inf:get_field(S.ifld.tier_tex)
                if tex ~= nil then
                    if all then I.c.quick_checks = I.c.quick_checks + 1 else T.c.frame_checks = T.c.frame_checks + 1 end
                    local bad_uvs = w.uvs == true and not ICON.uvs_q(tex)   -- the game put its holder back
                    local bad_seq = w.seq0 == true and u32(ICON.num(S.imd.get_seq:call(tex))) ~= 0
                    local bad_pat = w.pat ~= nil and u32(ICON.num(S.imd.get_pat:call(tex))) ~= w.pat
                    if (bad_pat or bad_uvs or bad_seq)
                            and not ICON.frame_fix(tex, li, w, bad_pat, bad_uvs, "tier", bad_seq, all) then
                        return false
                    end
                end
            end
        end
    end
    return true
end

-- Per-frame re-check (POST of ui5132.updateBoard / updateBonus): the game re-sets the patterns in its own
-- board update, so every call compares one remembered cell target (round robin, I.rr; the next one with
-- something to check) -- its forced pattern and "?" holder -- plus one remembered tier (T.rr), and only a mismatch
-- is rewritten (read back). The quick path (a setup / phase trigger, ICON.quick) checks every remembered want
-- at once, so a focus change is fixed in the same call. Plain data only (I.want / I.want_keys from the last full
-- pass); no table is allocated unless a fix is written. The bingo tiers' wants (icon.tier.w / keys) are checked
-- after the cells' (ICON.frame_tiers). A pending deferral (ICON.quick) runs its full pass here (src "deferred")
-- once due. Returns true when a full pass ran (its time is in its own perf timer).
function ICON.frame(ui)
    local I = S.icon
    I.c.frames = I.c.frames + 1
    local ph = ICON.num(ui:get_field(S.ifld.phase))
    if ph == nil or IC.WRITE_PHASE[ph] ~= true then return end
    -- another board than the remembered wants (DispBoardId), or a rescan pending: one fresh full pass as
    -- soon as the list has stopped sliding (a board switch without a cursor move would stay vanilla otherwise)
    if I.rescan or u32(ui:get_field(S.ifld.board_id)) ~= I.want_board then
        if ui:get_field(S.ifld.list_out) == true then return end
        I.c.frame_rescans = I.c.frame_rescans + 1
        ICON.pass(ui, "frame")
        return true
    end
    local due = I.defer_due
    if due ~= nil and clock() >= due and ui:get_field(S.ifld.list_out) ~= true then
        I.c.deferred_passes = I.c.deferred_passes + 1
        ICON.pass(ui, "deferred")                        -- a full pass: it clears the deferral
        return true
    end
    if I.want_keys[1] ~= nil and not ICON.frame_cells(ui) then return end   -- false = faulted
    if I.tier.keys[1] ~= nil then  -- its own pcall (no closure: the function itself)
        local tok, terr = pcall(ICON.frame_tiers, ui)
        if not tok then ICON.tier_error("frame_tiers", terr) end
    end
end

-- The per-frame cell check (ICON.frame; no allocation unless a fix is written): the next remembered want after the
-- cursor that has something to check (round robin), or with `all` (the quick path) every one. Returns false = faulted
function ICON.frame_cells(ui, all)
    local I = S.icon
    local grid = ui:get_field(S.ifld.board_gui)
    if grid == nil then return true end
    local gc = grid:get_field(S.ifld.grid_ctrl)
    if gc == nil then return true end
    local l = gc:get_field(IC.INFO_LIST)
    if l == nil then return true end
    local items, n = l:get_field("_items"), ICON.num(l:get_field("_size"))
    if items == nil or type(n) ~= "number" then return true end
    local keys = I.want_keys
    local nk = #keys
    if nk == 0 then return true end
    local first, last = 1, nk
    if not all then
        local pick, k = nil, I.rr
        for _ = 1, nk do
            k = k % nk + 1
            local w = I.want[keys[k]]
            if w ~= nil and (w.pat ~= nil or w.uvs == true) then pick = k; break end
        end
        if pick == nil then return true end              -- nothing to check (cells that show 13 themselves)
        I.rr = pick
        first, last = pick, pick
    end
    for k = first, last do
        local li = keys[k]
        local w = I.want[li]
        if w ~= nil and li < n and (w.pat ~= nil or w.uvs == true) then
            local gi = items:get_element(li)
            local tid = gi ~= nil and u32(gi:get_field(S.ifld.target)) or nil
            if tid ~= nil and tid ~= w.shop and I.c.frames - I.pass_frame >= IC.RESCAN_GAP then
                I.rescan = true                           -- the list changed under the wants: rescan next frame
            end
            if tid ~= nil and tid == w.shop then
                local tex = gi:get_field(S.ifld.tex_icon)
                if tex ~= nil then
                    if all then I.c.quick_checks = I.c.quick_checks + 1 else I.c.frame_checks = I.c.frame_checks + 1 end
                    local bad_uvs = w.uvs == true and not ICON.uvs_q(tex)   -- the game put its holder back
                    local bad_seq = w.seq0 == true and u32(ICON.num(S.imd.get_seq:call(tex))) ~= 0
                    local bad_pat = w.pat ~= nil and u32(ICON.num(S.imd.get_pat:call(tex))) ~= w.pat
                    if (bad_pat or bad_uvs or bad_seq)
                            and not ICON.frame_fix(tex, li, w, bad_pat, bad_uvs, nil, bad_seq, all) then
                        return false
                    end
                end
            end
        end
    end
    return true
end

-- A per-frame mismatch: rewrite what the remembered want says (read back). kind nil = a grid cell, "tier" = a bingo
-- tier (its fixes are counted in icon.tiers). quick = found by the quick path (counted in quick_fixes, notes src
-- "quick"; not in frame_fixes). Returns false = faulted
function ICON.frame_fix(tex, li, w, bad_pat, bad_uvs, kind, bad_seq, quick)
    local I = S.icon
    local sum = I.frame_sum
    sum.t, sum.src = ms(clock()), quick and "quick" or "frame"
    local c = { li = li, shop = w.shop, tex = tex, sealed = nil, kind = kind }
    local ok, bad, wrote = true, nil, false
    if bad_seq and S.imd.set_seq ~= nil then  -- a swap from a non-0 UV sequence: 0 first,
        I.wrote, wrote = true, true                      -- then our holder, then its 13
        ok, bad = ICON.write_seq(tex, 0)
    end
    if ok and bad_uvs and I.qh then                      -- a swapped element: our "?" holder again, then its 13
        I.wrote, wrote = true, true
        ok, bad = ICON.write_uvs(tex, I.qh, IC.ATLAS_Q)
        if ok then I.c.swap_fixes = I.c.swap_fixes + 1 end
        if ok and not bad_pat and w.pat ~= nil then bad_pat = u32(ICON.num(S.imd.get_pat:call(tex))) ~= w.pat end
    end
    if ok and bad_pat then I.wrote, wrote = true, true; ok, bad = ICON.write_pat(tex, w.pat) end
    if not wrote then return true end  -- nothing written: no fix counted
    if not ok and kind == "tier" then  -- a tier: only the tier part off
        ICON.tier_readback(c, bad, bad_pat and w.pat or nil, sum)
        return false
    end
    if not ok then
        I.c.readback_fail = I.c.readback_fail + 1
        ICON.note(c, "readback_fail", bad, bad_pat and w.pat or nil, sum)
        ICON.fault("readback_" .. bad, nil)
        return false
    end
    if quick then
        I.c.quick_fixes = I.c.quick_fixes + 1
        if kind ~= "tier" then I.c.rewritten = I.c.rewritten + 1 end
    elseif kind == "tier" then
        I.tier.c.frame_fixes = I.tier.c.frame_fixes + 1
    else
        I.c.frame_fixes = I.c.frame_fixes + 1
        I.c.rewritten = I.c.rewritten + 1
    end
    ICON.note(c, "frame_fixed", bad_uvs and "uv_sequence" or (bad_seq and "uv_sequence_no" or "pattern"),
              bad_pat and w.pat or nil, sum)
    return true
end

-- The per-frame hooks: PRE keeps this call's ui5132 only when there is something to keep (armed, remembered targets,
-- data); module functions, so no closure is created per frame. Pass-through always.
function ICON.frame_store(args)
    local st = storage()
    if st == nil then return end
    local ui = S.sdk.to_managed_object(args[2])
    if ui == nil then return end
    local I = S.icon
    local addr = S.sdk.to_int64(args[2])                 -- the last verified ui5132 address: no type check again
    if type(addr) == "number" and addr ~= 0 and addr == I.ui_addr then st.ssp_ic_frame = ui; return end
    local td = ui:get_type_definition()                  -- only a ui5132 (no closure: pcall on the method itself)
    local ok, n = false, nil
    if td ~= nil then ok, n = pcall(td.get_full_name, td) end  -- no type: rejected, never a fault
    if ok and n == UI then
        st.ssp_ic_frame = ui
        if type(addr) == "number" and addr ~= 0 then I.ui_addr = addr end
    else I.c.frame_foreign = I.c.frame_foreign + 1 end  -- another receiver
end

function ICON.fpre(args)
    local I = S.icon
    if I.state == "armed" and (I.want_keys[1] ~= nil or I.tier.keys[1] ~= nil or I.rescan or I.defer_due ~= nil)
            and S.data ~= nil then
        local ok, err = pcall(ICON.frame_store, args)
        if not ok then ICON.fault("frame_pre", err) end
    end
    return S.co
end

function ICON.fpost(retval)
    local I = S.icon
    if I.state ~= "armed" or (I.want_keys[1] == nil and I.tier.keys[1] == nil and not I.rescan
                              and I.defer_due == nil) then return retval end
    local st = storage()
    local ui = st ~= nil and st.ssp_ic_frame or nil
    if ui == nil then return retval end
    st.ssp_ic_frame = nil
    local t0 = clock()
    local ok, ran = pcall(ICON.frame, ui)
    if not ok then ICON.fault("frame", ran)
    elseif ran ~= true then IC.tadd("frame", t0) end     -- the check itself (a full pass has its own timer)
    return retval
end
