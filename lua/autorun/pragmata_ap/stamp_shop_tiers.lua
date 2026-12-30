--
-- pragmata_ap.stamp_shop_tiers -- the same "?" for the Bingo tier icons above the board, with its own fault
-- latch so a tier problem never switches off the cells.
--

local core = require("pragmata_ap.stamp_shop_core")
local BOUGHT_BIT, IC, ICON, TIER, S, short = core.BOUGHT_BIT, core.IC, core.ICON, core.TIER, core.S, core.short
local u32, has_bit, emit, clean, starts = core.u32, core.has_bit, core.emit, core.clean, core.starts

-- Bingo tier icons. Every unbought bingo tier with an entry (kind "bingo"; no class is needed) shows the same
-- "?" in its tier icon above the board; reached (= bought) tiers stay vanilla. Only field reads and the cells'
-- verified Texture getters / setters are used; no new native method.
-- Chain: ui5132._BonusGui (app.InGameShopBoardBonusGui) .ListCtrl (app.gui.FluentListController`1 ->
-- FluentCtrlBase`1 -> ScrollCtrlBase`1) .<InfoList>k__BackingField = a List`1 of
-- app.InGameShopBoardBonusGui.ListInfo -> ListInfo.TexIcon (via.gui.Texture) and ListInfo.TargetId (UInt32).
-- TargetId = the tier shop id a tier focus passes to InformationGui.setup (TIER_IDS). Bought = Unit(tier id)
-- StateBits bit 0x01.
-- Same machinery as the cells: pattern 13 on the "?" atlas and UV sequence 0, else the Mod cells' "?" holder
-- swap (icon_other_atlas "swap", shared SWAP_CAP; on a non-0 UV sequence also set_UVSequenceNo(0)), the phase
-- gates (writes at 6 / 7 / 8, restore only in the other open phases, holders back at the Close) and the
-- per-frame re-check (POST updateBoard / updateBonus). Plain-data state per tier list index (icon.tier).
-- Own fault latch: a tier readback mismatch or a Lua error in a tier call switches only the tier part off
-- (icon.tiers.state "faulted" / "error"); the cells keep working. The tier part is also off when a tier field
-- is unverified at install ("unverified") or after TIER_FAIL_MAX consecutive failed list reads in full passes
-- on a settled list ("unresolved"). Tiers are read after the cells in the same passes. configure
-- icon_tiers = false turns the tier part off.
-- A forced tier pattern goes back on restore even when the tier is reached now: the tier picture is the
-- reward's own, and a "?" must not stay on a reached tier.
-- Summary block icon.tiers: counters, first_fail ("why@phase"), the resolved chain types and the first read's
-- vanilla rows. The icon block's shared swap counters and "tier" rows cover the tiers too.

-- ---------------------------------------------------------------------------
-- The bingo tier icons (after SPECS): the same "?" on every unbought tier with an entry
-- ---------------------------------------------------------------------------
function ICON.tier_on() return S.icon.tier.state == "armed" end

-- the shown board's bingo tier ListInfos in list order (false = an empty slot), or nil + why; runtime type checks like
-- ICON.cells. Returns list, nil, the bonus gui, its list controller, the list (the chain record)
function ICON.tier_list(ui)
    local bg = ui:get_field(S.ifld.bonus_gui)
    if bg == nil then return nil, "no_bonus_gui" end
    if ICON.tname(bg) ~= IC.BONUS then return nil, "bonus_gui_type" end
    local lc = bg:get_field(S.ifld.bonus_list)
    if lc == nil then return nil, "no_list_ctrl" end
    if not starts(ICON.tname(lc), IC.FLUENT) then return nil, "list_ctrl_type" end
    local l = lc:get_field(IC.INFO_LIST)
    if l == nil then return nil, "no_tier_list" end
    local out, why = ICON.list_items(l, IC.TIER_CAP)
    if out == nil then return nil, "tier_" .. tostring(why) end
    return out, nil, bg, lc, l
end

-- one ListInfo -> a tier record for this pass (kind "tier"; inf / tex / holder for this pass only), or nil (not a
-- ListInfo, no via.gui.Texture icon). mgr nil = no bought read (the Close)
function ICON.read_tier(inf, mgr, li)
    local I, T = S.icon, S.icon.tier
    if ICON.tname(inf) ~= IC.LISTINFO then T.c.skipped_not_listinfo = T.c.skipped_not_listinfo + 1; return nil end
    local tex = inf:get_field(S.ifld.tier_tex)
    if ICON.tname(tex) ~= IC.TEX then T.c.skipped_not_texture = T.c.skipped_not_texture + 1; return nil end
    local c = { kind = "tier", li = li, tex = tex, shop = u32(inf:get_field(S.ifld.tier_target)), ours = false }
    c.pat = u32(ICON.num(S.imd.get_pat:call(tex)))
    c.seq = u32(ICON.num(S.imd.get_seq:call(tex)))
    local h = S.imd.tx_uvs:call(tex)
    if h ~= nil then
        c.atlas = clean(S.imd.res_path:call(h), IC.PATH_MAX)
        c.holder = h  -- this pass only (a new swap keeps it, with a ref)
    end
    c.taddr = ICON.key_of(tex, "tt" .. li)               -- the texture element (the swap records)
    local sw = I.swap[c.taddr]
    if sw ~= nil then                                    -- tier and cell ids are disjoint: a reuse never matches
        if sw.shop ~= c.shop then ICON.swap_drop(c.taddr, sw, "element_reused"); sw = nil
        else sw.seen = I.pass_n end
    end
    c.swap = sw
    c.ours = sw ~= nil                                   -- a swapped element (its holder is ours)
    local o = T.orig[li]
    if o ~= nil and o.shop ~= c.shop then T.orig[li], o = nil, nil end   -- the element now holds another tier
    c.forced = o ~= nil and c.pat == IC.PAT_Q
    if c.shop ~= nil and mgr ~= nil then
        local ok, b = pcall(ICON.unit_bits, mgr, c.shop)
        if ok and b ~= nil then c.bought = has_bit(b, BOUGHT_BIT) end
    end
    return c
end

-- c = a tier record (read_tier), d = the file data or nil, wrote = this boot ran an icon setter, swap_ok = a tier on
-- another atlas gets the "?" holder swap (icon_other_atlas "swap"). Returns act ("target" | "restore" | "skip"), why
-- ("tier" for a target, else the reason), want_pat (13 only on the "?" atlas, else nil). No class: plain only.
-- seq_ok = a tier on a non-0 UV sequence is a target too (the swap + set_UVSequenceNo(0); ICON.seq_ok()).
function core.tier_decide(c, d, wrote, swap_ok, seq_ok)
    local why = nil
    if d == nil then why = "no_data"
    elseif c.shop == nil or not TIER[c.shop] then why = "not_tier"
    else
        local e = d.by_id[c.shop]
        if e == nil or e.kind ~= "bingo" then why = "no_entry"
        elseif c.bought == nil then return "skip", "bought_unknown"
        elseif c.bought then why = "bought"
        elseif c.pat == nil or c.seq == nil or c.atlas == nil then return "skip", "unreadable"
        elseif c.seq ~= 0 and seq_ok ~= true then why = "other_sequence"  -- 13 = "?" holds for sequence 0 only
        elseif c.atlas ~= IC.ATLAS_Q and swap_ok ~= true then why = "other_atlas"
        end
    end
    if why == nil then
        if c.atlas == IC.ATLAS_Q and c.seq == 0 and c.pat ~= IC.PAT_Q then return "target", "tier", IC.PAT_Q end
        return "target", "tier", nil
    end
    if wrote and (c.ours or c.forced) then return "restore", why end
    return "skip", why
end

-- a failed tier list read: counted (first_fail = "why@phase"); TIER_FAIL_MAX in a row in full passes on a settled
-- list (counts = true) switch the tier part off for the boot. Returns true (the pass goes on: the cells are done)
function ICON.tier_fail(why, ph, counts)
    local T = S.icon.tier
    T.c.read_fails = T.c.read_fails + 1
    if T.first_fail == nil then T.first_fail = tostring(why) .. "@" .. tostring(ph) end
    if counts then
        T.fails = T.fails + 1
        if T.fails >= IC.TIER_FAIL_MAX then ICON.tier_off("unresolved", why) end
    end
    return true
end

-- the tier part stops (the cells go on): its wants go; a swapped tier's record is dropped (our ref released; the game
-- re-sets its holders itself)
function ICON.tier_off(state, why)
    local I, T = S.icon, S.icon.tier
    T.state, T.why = state, why
    for k in pairs(T.w) do T.w[k] = nil end
    for i = #T.keys, 1, -1 do T.keys[i] = nil end
    for k, rec in pairs(I.swap) do
        if rec.kind == "tier" then ICON.swap_drop(k, rec, "tier_off") end
    end
    pcall(emit, { kind = "icon", decision = "tiers_off", reason = why })
end

-- what the per-frame check must keep for a tier (plain data per tier list index); nothing when it shows 13 itself
function ICON.tier_want(c, wp)
    local T = S.icon.tier
    local pat = (wp ~= nil or c.forced or c.swap ~= nil) and IC.PAT_Q or nil
    if pat == nil then return end
    T.w[c.li] = { shop = c.shop, pat = pat, uvs = c.swap ~= nil or nil, seq0 = ICON.seq_swapped(c) or nil }
    T.keys[#T.keys + 1] = c.li
end

-- a readback mismatch on a tier: counted, noted, only the tier part off (tier_off stops every tier
-- native call; the cells' pass goes on). Returns true (the tier loop stops at its tier_on check)
function ICON.tier_readback(c, bad, wp, sum)
    local T = S.icon.tier
    T.c.readback_fail = T.c.readback_fail + 1
    ICON.note(c, "readback_fail", bad, wp, sum)
    ICON.tier_off("faulted", "readback_" .. tostring(bad))
    return true
end

-- a Lua error in a tier call (its own pcall at each call site): only the tier part off, the cells unaffected
function ICON.tier_error(where, err)
    local T = S.icon.tier
    T.c.errors = T.c.errors + 1
    T.last_error = short(where, err)
    ICON.tier_off("error", T.last_error)
end

-- a target tier in a full pass: another atlas first gets our "?" holder (ICON.swap_apply, shared with the Mod cells
-- and their SWAP_CAP), then pattern 13 (read back). Returns true (a mismatch: tier_readback, the tier part off)
function ICON.tier_target(c, wp, sum)
    local I, T = S.icon, S.icon.tier
    local other = c.atlas ~= IC.ATLAS_Q or c.seq ~= 0        -- the swap (+ sequence 0 for a non-0 sequence)
    if other then
        local had = c.swap ~= nil
        local ok, bad = ICON.swap_apply(c, sum)
        if ok == nil then                                -- no swap possible: the tier stays vanilla
            I.swap_why = I.swap_why or I.qh_why or bad
            sum.skip = sum.skip + 1
            local k = "skipped_" .. bad
            if T.c[k] ~= nil then T.c[k] = T.c[k] + 1 end
            return true
        end
        if not ok then return ICON.tier_readback(c, bad, nil, sum) end
        if not had then T.c.swaps = T.c.swaps + 1 end
        if c.pat ~= IC.PAT_Q then wp = IC.PAT_Q end      -- the "?" of the swapped atlas
    end
    if wp == nil then
        sum.keep, T.c.already = sum.keep + 1, T.c.already + 1
        ICON.tier_want(c, nil)
        return true
    end
    sum.write = sum.write + 1
    I.wrote = true                                       -- a setter runs now (basis of the restore rule)
    local ok, bad = ICON.write_pat(c.tex, wp)
    if not ok then return ICON.tier_readback(c, bad, wp, sum) end
    T.c.written = T.c.written + 1
    if T.done[c.li] == c.shop then T.c.rewritten = T.c.rewritten + 1 end   -- the game had reset this tier
    T.done[c.li] = c.shop
    if c.swap == nil then T.orig[c.li] = { shop = c.shop, pat = c.pat } end   -- a swapped one: in its swap record
    ICON.note(c, "written", "tier", wp, sum)
    ICON.tier_want(c, wp)
    return true
end

-- the pattern a tier restore puts back (nil = none): the one this boot's write replaced, only while the element still
-- holds that tier id and still shows the forced 13 -- also when the tier is reached now
function ICON.tier_orig_pat(c)
    local o = S.icon.tier.orig[c.li]
    if o == nil or o.shop ~= c.shop or c.pat ~= IC.PAT_Q or o.pat == nil or o.pat == IC.PAT_Q then return nil end
    return o.pat
end

-- a known non-target tier carrying our state: a swapped one gets its own holder + pattern back (swap_end), else the
-- pattern a write replaced. Returns true (a mismatch: tier_readback, the tier part off)
function ICON.tier_restore(c, why, sum)
    local I, T = S.icon, S.icon.tier
    local rec = c.swap
    local wp = rec == nil and ICON.tier_orig_pat(c) or nil
    if rec == nil and wp == nil then
        sum.skip = sum.skip + 1
        local k = "skipped_" .. tostring(why)
        if T.c[k] ~= nil then T.c[k] = T.c[k] + 1 end
        return true
    end
    sum.restore = sum.restore + 1
    local ok, bad = true, nil
    if rec ~= nil then ok, bad = ICON.swap_end(c, rec, "restored") end
    if ok and wp ~= nil then ok, bad = ICON.write_pat(c.tex, wp) end
    if not ok then return ICON.tier_readback(c, bad, wp, sum) end
    T.c.restored = T.c.restored + 1
    if wp ~= nil then T.c.pattern_restored = T.c.pattern_restored + 1 end
    T.done[c.li], T.orig[c.li] = nil, nil
    ICON.note(c, "restored", why, wp, sum)
    return true
end

-- once per boot (always on, bounded): the resolved chain's runtime types (at the first good read) and the first full
-- pass's tier rows (before that pass's first tier write: the vanilla state)
function ICON.tier_first(list, tiers, d, bg, lc, l)
    local I, T = S.icon, S.icon.tier
    if T.chain == nil then
        local elem = nil
        for _, x in ipairs(list) do if x then elem = ICON.tname(x); break end end
        local function cut(s) return type(s) == "string" and string.sub(s, 1, IC.PATH_MAX) or nil end
        T.chain = { __order = IC.CHAIN_ORDER, bonus = cut(ICON.tname(bg)), ctrl = cut(ICON.tname(lc)),
                    list = cut(ICON.tname(l)), elem = cut(elem), n = #list }
    end
    if T.first ~= nil or #tiers == 0 then return end
    local rows = {}
    for _, c in ipairs(tiers) do
        local r = { __order = IC.TIER_ROW, li = c.li, shop = c.shop, entry = d ~= nil and d.by_id[c.shop] ~= nil,
                    bought = c.bought, atlas = c.atlas == IC.ATLAS_Q and "q" or c.atlas, pat = c.pat, seq = c.seq }
        rows[#rows + 1] = r
    end
    T.first = rows
end

-- the tiers in one pass (after the cells; the same phase rules: board = a write phase, else restore only). byp = a
-- holder per original path from this pass's cells (swap_end without a ref of our own). Called in its own pcall:
-- nothing here faults the cells; a tier readback mismatch switches the tier part off (the loop stops).
function ICON.tier_pass(ui, d, board, sum, mgr, byp)
    local I, T = S.icon, S.icon.tier
    if not ICON.tier_on() then return true end
    local list, why, bg, lc, l = ICON.tier_list(ui)
    if list == nil then return ICON.tier_fail(why, sum.phase, board and not sum.list_out) end
    if board then T.fails = 0 end
    T.c.reads = T.c.reads + 1
    local tiers = {}
    for i, inf in ipairs(list) do
        if inf then
            local c = ICON.read_tier(inf, mgr, i - 1)
            if c ~= nil then tiers[#tiers + 1] = c end
        end
    end
    sum.tiers = #tiers
    T.c.tiers = T.c.tiers + #tiers
    if board and (T.chain == nil or T.first == nil) then ICON.tier_first(list, tiers, d, bg, lc, l) end
    if I.swap_n > 0 then
        for _, c in ipairs(tiers) do
            if c.swap == nil and c.holder ~= nil and c.atlas ~= nil and byp[c.atlas] == nil then
                byp[c.atlas] = c.holder
            end
        end
        for _, c in ipairs(tiers) do
            if c.swap ~= nil then c.back = byp[c.swap.path] end
        end
    end
    local swap_ok, seq_ok = I.other_mode == "swap", ICON.seq_ok()
    for _, c in ipairs(tiers) do
        if not ICON.tier_on() then break end             -- a readback mismatch switched the tier part off
        local act, tw, wp = core.tier_decide(c, d, I.wrote, swap_ok, seq_ok)
        if (act == "target" and c.atlas ~= IC.ATLAS_Q) or tw == "other_atlas" then ICON.other_atlas(c.atlas) end
        if act == "target" then
            T.c.targets = T.c.targets + 1
            if board then
                ICON.tier_target(c, wp, sum)
            elseif wp ~= nil or c.atlas ~= IC.ATLAS_Q or c.seq ~= 0 then
                sum.skip, T.c.write_deferred = sum.skip + 1, T.c.write_deferred + 1   -- written at 6 / 7 / 8
            else
                sum.keep, T.c.already = sum.keep + 1, T.c.already + 1
            end
        elseif act == "restore" then
            ICON.tier_restore(c, tw, sum)
        else
            sum.skip = sum.skip + 1
            local k = "skipped_" .. tostring(tw)
            if T.c[k] ~= nil then T.c[k] = T.c[k] + 1 end
        end
    end
    return true
end

-- the Close (21): the swapped tiers' own holders back (no failure count, no bought read; its own pcall)
function ICON.tier_close(ui, sum)
    local I = S.icon
    if not ICON.tier_on() then return end
    local any = false
    for _, rec in pairs(I.swap) do if rec.kind == "tier" then any = true end end
    if not any then return end
    local list = ICON.tier_list(ui)
    if list == nil then return end                       -- the game re-sets its holders itself (the records stay)
    local tiers = {}
    for i, inf in ipairs(list) do
        if inf then
            local c = ICON.read_tier(inf, nil, i - 1)
            if c ~= nil then tiers[#tiers + 1] = c end
        end
    end
    sum.tiers = #tiers
    ICON.close_swaps(tiers, sum)
end

-- the tier sub-block icon.tiers (always on with the icon part; bounded)
function ICON.tier_block()
    local I, T = S.icon, S.icon.tier
    local counters = { __order = IC.TIER_COUNTERS }
    for _, n in ipairs(IC.TIER_COUNTERS) do counters[n] = T.c[n] end
    local sw = 0
    for _, r in pairs(I.swap) do if r.kind == "tier" then sw = sw + 1 end end
    return { __order = IC.TIER_ORDER, state = T.state, why = T.why, first_fail = T.first_fail, fails = T.fails,
             wanted = #T.keys, swapped = sw, chain = T.chain, first = T.first, counters = counters,
             last_error = T.last_error }
end
