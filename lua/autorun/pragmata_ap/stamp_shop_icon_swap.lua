--
-- pragmata_ap.stamp_shop_icon_swap -- icon part writes: forcing and restoring a cell pattern and the swap of
-- Mod cells onto our own "?" holder (the original holder is kept until it is put back).
--

local core = require("pragmata_ap.stamp_shop_core")
local IC, ICON, S, clock, ms, short = core.IC, core.ICON, core.S, core.clock, core.ms, core.short
local clean = core.clean

-- a target cell in a full pass. Returns false = faulted (the pass stops)
function ICON.target(c, cls, wp, sum)
    local I = S.icon
    -- a Mod cell, a cell on a non-0 UV sequence (icon_decide seq_ok), or a reset swap
    if (c.atlas ~= IC.ATLAS_Q or c.seq ~= 0) and I.other_mode == "swap" then
        local ok, bad = ICON.swap_apply(c, sum)
        if ok == nil then                                -- no swap possible: the cell stays vanilla
            I.swap_why = I.swap_why or I.qh_why or bad   -- the install / create reason first
            sum.skip = sum.skip + 1
            local k = "skipped_" .. bad
            if I.c[k] ~= nil then I.c[k] = I.c[k] + 1 end
            return true
        end
        if not ok then
            I.c.readback_fail = I.c.readback_fail + 1
            ICON.note(c, "readback_fail", bad, nil, sum)
            ICON.fault("readback_" .. bad, nil)
            return false
        end
        if c.pat ~= IC.PAT_Q then wp = IC.PAT_Q end      -- the "?" of the swapped atlas
    end
    if wp == nil then
        sum.keep, I.c.already = sum.keep + 1, I.c.already + 1
        ICON.want(c, wp)
        return true
    end
    sum.write = sum.write + 1
    I.wrote = true                                       -- a setter runs now (basis of the restore rule)
    local ok, bad = ICON.write_pat(c.tex, wp)
    if not ok then
        I.c.readback_fail = I.c.readback_fail + 1
        ICON.note(c, "readback_fail", bad, wp, sum)
        ICON.fault("readback_" .. bad, nil)
        return false
    end
    I.c.written = I.c.written + 1
    if I.done[c.li] == c.shop then I.c.rewritten = I.c.rewritten + 1 end   -- the game had reset this cell
    I.done[c.li] = c.shop
    if c.swap == nil then I.orig[c.li] = { shop = c.shop, pat = c.pat } end   -- what this write replaced
                                                         -- (a swapped element: in its swap record)
    ICON.note(c, "written", cls, wp, sum)
    ICON.want(c, wp)
    return true
end

-- a known non-target cell carrying our state: a swapped element gets its own holder + pattern back (swap_end), else
-- the forced pattern goes back (unless the cell is bought now). Returns false = faulted
function ICON.restore(c, why, sum)
    local I = S.icon
    local rec = c.swap                                   -- a swapped Mod element: its holder + pattern (swap_end)
    local wp = rec == nil and ICON.orig_pat(c, why) or nil
    if rec == nil and wp == nil then
        sum.skip = sum.skip + 1
        local k = "skipped_" .. tostring(why)
        if I.c[k] ~= nil then I.c[k] = I.c[k] + 1 end
        return true
    end
    sum.restore = sum.restore + 1
    local ok, bad = true, nil
    if rec ~= nil then ok, bad = ICON.swap_end(c, rec, "restored") end
    if ok and wp ~= nil then ok, bad = ICON.write_pat(c.tex, wp) end
    if not ok then
        I.c.readback_fail = I.c.readback_fail + 1
        ICON.note(c, "readback_fail", bad, wp, sum)
        ICON.fault("readback_" .. bad, nil)
        return false
    end
    I.c.restored = I.c.restored + 1
    if wp ~= nil then I.c.pattern_restored = I.c.pattern_restored + 1 end
    I.done[c.li], I.orig[c.li] = nil, nil
    ICON.note(c, "restored", why, wp, sum)
    return true
end

-- the other atlas a target uses (no pattern change there): each path once in the block (at most ATLAS_CAP paths)
function ICON.other_atlas(path)
    local I = S.icon
    I.c.other_atlas = I.c.other_atlas + 1
    if I.atlases[path] ~= nil then I.atlases[path] = I.atlases[path] + 1
    elseif I.atlas_n < IC.ATLAS_CAP then I.atlases[path], I.atlas_n = 1, I.atlas_n + 1 end
end

-- the pattern a restore puts back (nil = none): the one this boot's write replaced, unless the cell is bought now
-- (its art is game-owned), and only while the element still holds that shop id and still shows the forced 13
function ICON.orig_pat(c, why)
    local o = S.icon.orig[c.li]
    if o == nil or why == "bought" or o.shop ~= c.shop or c.pat ~= IC.PAT_Q or o.pat == nil or o.pat == IC.PAT_Q then
        return nil
    end
    return o.pat
end

-- ---------------------------------------------------------------------------
-- The Mod cell swap (configure icon_other_atlas "swap")
-- ---------------------------------------------------------------------------
-- our own "?" holder (sdk.create_resource + create_holder, each add_ref'd, its path read
-- back), one per boot; a failure is cached and logged (swap_why) and there is no swap. Returns the holder, or nil
function ICON.qholder()
    local I = S.icon
    if I.qh ~= nil then return I.qh or nil end
    I.qh = false
    local cr = S.sdk.create_resource
    if type(cr) ~= "function" then I.qh_why = "create_resource_unavailable"; return nil end
    local ok, h, why = pcall(function()
        local r = cr(IC.UVS_RES, IC.ATLAS_Q)
        if r == nil then return nil, "create_nil" end
        r = r:add_ref()
        if r == nil then return nil, "add_ref_nil" end
        local x = r:create_holder(IC.UVS_HOLDER)
        if x == nil then return nil, "holder_nil" end
        x = x:add_ref()
        if x == nil then return nil, "add_ref_nil" end
        if clean(S.imd.res_path:call(x), IC.PATH_MAX) ~= IC.ATLAS_Q then return nil, "holder_path" end
        return x
    end)
    if not ok then I.qh_why = short("create", h); return nil end
    if h == nil then I.qh_why = why or "create_failed"; return nil end
    I.qh = h
    return h
end

-- The swap on a target cell on another atlas: our own "?" holder, read back by its path. A new swap remembers the
-- element's original holder (with a ref of our own) and pattern (at most SWAP_CAP at once); a swapped element the
-- game reset gets our holder again. Returns true; false + the failed property; nil + why (no swap possible)
function ICON.swap_apply(c, sum)
    local I = S.icon
    if S.imd.set_uvs == nil then return nil, "swap_unavailable" end
    if c.seq ~= 0 and S.imd.set_seq == nil then return nil, "swap_unavailable" end  -- the decide step keeps it out
    if ICON.qholder() == nil then return nil, "swap_unavailable" end
    local rec = c.swap
    if rec == nil then
        if I.swap_n >= IC.SWAP_CAP then return nil, "swap_cap" end
        if c.holder == nil or c.taddr == nil then return nil, "swap_unavailable" end
        local held = pcall(function() c.holder:add_ref() end)  -- a ref of our own
        rec = { shop = c.shop, li = c.li, kind = c.kind, cls = c.cls, path = c.atlas, holder = c.holder, held = held,
                seq = c.seq, pat = c.pat, t = sum.t, seen = I.pass_n }   -- kind: nil = a grid cell, "tier" = a tier
        I.swap[c.taddr], I.swap_n, c.swap = rec, I.swap_n + 1, rec
        I.c.swaps = I.c.swaps + 1
    else
        I.c.swap_reapplied = I.c.swap_reapplied + 1      -- the game put its own holder (or sequence) back
    end
    I.wrote = true
    local ok, bad = true, nil
    if c.seq ~= 0 then  -- sequence 0 first: it exists on every
        ok, bad = ICON.write_seq(c.tex, 0)  -- atlas, and our "?" atlas has only sequence 0,
        if not ok then return false, bad end  -- so no write leaves an index out of range
        c.seq = 0
    end
    ok, bad = ICON.write_uvs(c.tex, I.qh, IC.ATLAS_Q)
    if not ok then return false, bad end
    c.atlas = IC.ATLAS_Q
    return true
end

-- A swapped element ends (the cell is no target, the club closes): while it still uses our "?" holder its original
-- goes back (the kept one while we hold a ref on it, else one of that path from another cell of the pass), read back
-- by its path; its UV sequence goes back while it still shows our 0 (a non-0 original only); its pattern goes back
-- while it still shows 13 (13 on the Mod atlas is another Mod icon); then the record and our ref go. Order: holder,
-- sequence, pattern, each read back (the swap itself writes sequence 0 first, then the holder). Returns true,
-- or false + the failed property
function ICON.swap_end(c, rec, how)
    local ok, bad = true, nil
    local back = nil
    if c.atlas == IC.ATLAS_Q then
        back = (not rec.held and c.back ~= nil) and "cell" or "kept"
        ok, bad = ICON.write_uvs(c.tex, back == "cell" and c.back or rec.holder, rec.path)
    else
        how = "game_reset"                               -- the game's own holder already: nothing to put back
    end
    if ok and rec.seq ~= nil and rec.seq ~= 0 and c.seq == 0 and S.imd.set_seq ~= nil then
        ok, bad = ICON.write_seq(c.tex, rec.seq)
    end
    if ok and c.pat == IC.PAT_Q and rec.pat ~= nil and rec.pat ~= IC.PAT_Q then
        ok, bad = ICON.write_pat(c.tex, rec.pat)
    end
    if ok then ICON.swap_drop(c.taddr, rec, how, back) end
    return ok, bad
end

-- a swap record goes (how: restored / closed / game_reset / element_reused / not_seen); our ref on the kept holder is
-- released (only a ref we took)
function ICON.swap_drop(taddr, rec, how, back)
    local I = S.icon
    I.swap[taddr], I.swap_n = nil, I.swap_n - 1
    if how == "restored" or how == "closed" then I.c.swap_restored = I.c.swap_restored + 1
    else I.c.swap_dropped = I.c.swap_dropped + 1 end
    I.swap_last = { __order = IC.SWAP_ORDER, shop = rec.shop, li = rec.li, kind = rec.kind, cls = rec.cls,
                    path = rec.path, seq = rec.seq, pat = rec.pat, held = rec.held, t = ms(clock()), how = how,
                    back = back }
    if rec.held then pcall(function() rec.holder:release() end) end
end
