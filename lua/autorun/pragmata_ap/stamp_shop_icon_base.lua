--
-- pragmata_ap.stamp_shop_icon_base -- icon part basics: reading a board cell, the decision whether a cell
-- gets the "?" picture, and the read-back pattern / sequence setters.
--

local core = require("pragmata_ap.stamp_shop_core")
local BOUGHT_BIT, GRIDINFO, UNIT, IC, ICON, CELL =
    core.BOUGHT_BIT, core.GRIDINFO, core.UNIT, core.IC, core.ICON, core.CELL
local S, short, nint, u32, has_bit, full_name = core.S, core.short, core.nint, core.u32, core.has_bit, core.full_name
local emit, clean, class_of, starts = core.emit, core.clean, core.class_of, core.starts

function ICON.active() return S.icon.state == "armed" end

-- number, or a boxed primitive (m_value / value__), else nil
function ICON.num(v)
    if type(v) == "number" then return v end
    if type(v) ~= "userdata" and type(v) ~= "table" then return nil end
    for _, k in ipairs({ "m_value", "value__" }) do
        local ok, n = pcall(function() return v:get_field(k) end)
        if ok and type(n) == "number" then return n end
    end
    return nil
end

-- runtime type full name of a managed object, or nil
function ICON.tname(o)
    if type(o) ~= "userdata" and type(o) ~= "table" then return nil end
    return full_name(o:get_type_definition())
end

-- a texture element's identity: its address (a list index is not: a 3x3 and a 4x4 board map them to other
-- elements), else a per-list-index fallback
function ICON.key_of(p, fallback)
    local aok, a = pcall(p.get_address, p)
    if aok and type(a) == "number" and a ~= 0 then return a end
    return fallback
end

-- Decides one cell's action. c = { shop, bought (true / false / nil = unreadable), pat, seq, atlas, ours (the element
-- shows our state: a swapped Mod holder), forced (this boot forced this element's pattern for this shop and it
-- still shows 13), sealed }; d = the file data or nil; wrote = this boot ran an icon setter; sealed_ok = sealed
-- cells are targets; other_ok = a cell on another atlas is a target too (the Mod swap; else skipped as
-- "other_atlas"). Returns act ("target" | "restore" | "skip"), why (the class word for a target, else the
-- reason), want_pat (13 only on the "?" atlas ATLAS_Q, else nil). Restore happens only after this boot wrote,
-- and only on a cell known not to be a target (an unreadable bought state is left alone). seq_ok = a cell on a
-- non-0 UV sequence is a target too (the swap: our holder + set_UVSequenceNo(0) + 13; only with the verified
-- SEQ group and icon_other_atlas "swap"); else it is skipped as "other_sequence".
function core.icon_decide(c, d, wrote, sealed_ok, other_ok, seq_ok)
    local why, cls = nil, nil
    if d == nil then why = "no_data"
    elseif c.shop == nil or not CELL[c.shop] then why = "not_cell"
    else
        local e = d.by_id[c.shop]
        if e == nil or e.kind ~= "cell" then why = "no_entry"
        elseif c.bought == nil then return "skip", "bought_unknown"
        elseif c.bought then why = "bought"
        else
            cls = class_of(e.flags)
            if cls == nil then why = "unknown_class"
            elseif c.sealed and not sealed_ok then why = "sealed"
            elseif c.pat == nil or c.seq == nil or c.atlas == nil then
                return "skip", "unreadable"
            elseif c.seq ~= 0 and seq_ok ~= true then why = "other_sequence"  -- 13 = "?" holds for sequence 0 only
            elseif c.atlas ~= IC.ATLAS_Q and other_ok ~= true then why = "other_atlas"
            end
        end
    end
    if why == nil then
        if c.atlas == IC.ATLAS_Q and c.seq == 0 and c.pat ~= IC.PAT_Q then return "target", cls, IC.PAT_Q end
        return "target", cls, nil
    end
    if wrote and (c.ours or c.forced) then return "restore", why end
    return "skip", why
end

-- Unit(id) StateBits through the icon part's own verified findUnit / unit fields, or nil
function ICON.unit_bits(mgr, id)
    local u = S.imd.find:call(mgr, id)
    if u == nil or full_name(u:get_type_definition()) ~= UNIT then return nil end
    if u32(S.iufld.hash:get_data(u)) ~= id then return nil end
    return u32(S.iufld.bits:get_data(u))
end

-- the shown board's GridInfos in list order (false = an empty slot), or nil + why. Runtime checks: _GridCtrl is a
-- ScrollGridController`1, its InfoList a List`1 of at most CELL_CAP entries.
function ICON.cells(grid)
    if grid == nil then return nil, "no_grid" end
    local gc = grid:get_field(S.ifld.grid_ctrl)
    if gc == nil then return nil, "no_grid_ctrl" end
    if not starts(ICON.tname(gc), IC.GRIDCTL) then return nil, "grid_ctrl_type" end
    local l = gc:get_field(IC.INFO_LIST)
    if l == nil then return nil, "no_info_list" end
    return ICON.list_items(l, IC.CELL_CAP)
end

-- a List`1's elements in order (false = an empty slot), at most cap, or nil + why (the cells' and the tiers' lists)
function ICON.list_items(l, cap)
    if not starts(ICON.tname(l), IC.LIST) then return nil, "info_list_type" end
    local items, n = l:get_field("_items"), nint(ICON.num(l:get_field("_size")), 0, 65535)
    if items == nil or n == nil then return nil, "list_fields" end
    if n > cap then return nil, "list_too_long" end
    local size = nint(ICON.num(items:get_size()), 0, 65535)
    if size == nil or size < n then return nil, "list_size" end
    local out = {}
    for i = 0, n - 1 do out[i + 1] = items:get_element(i) or false end
    return out
end

-- one GridInfo -> a cell record for this pass (gi / tex are kept for this pass only), or nil (not a
-- GridInfo, no via.gui.Texture icon)
function ICON.read_cell(gi, mgr, li)
    local I = S.icon
    if ICON.tname(gi) ~= GRIDINFO then I.c.skipped_not_gridinfo = I.c.skipped_not_gridinfo + 1; return nil end
    local tex = gi:get_field(S.ifld.tex_icon)
    if ICON.tname(tex) ~= IC.TEX then I.c.skipped_not_texture = I.c.skipped_not_texture + 1; return nil end
    local c = { li = li, gi = gi, tex = tex, shop = u32(gi:get_field(S.ifld.target)),
                seal = u32(gi:get_field(S.ifld.seal_id)), sealed = false, ours = false }
    c.pat = u32(ICON.num(S.imd.get_pat:call(tex)))
    c.seq = u32(ICON.num(S.imd.get_seq:call(tex)))
    local h = S.imd.tx_uvs:call(tex)
    if h ~= nil then
        c.atlas = clean(S.imd.res_path:call(h), IC.PATH_MAX)
        c.holder = h  -- this pass only (a new swap keeps it, with a ref)
    end
    c.taddr = ICON.key_of(tex, "t" .. li)                -- the texture element (the Mod swap records)
    local sw = I.swap[c.taddr]
    if sw ~= nil then
        if sw.shop ~= c.shop then ICON.swap_drop(c.taddr, sw, "element_reused"); sw = nil  -- left to the game
        else sw.seen = I.pass_n end
    end
    c.swap = sw
    if c.swap ~= nil then c.ours = true end                  -- a swapped Mod element (its holder is ours)
    local o = I.orig[li]
    if o ~= nil and o.shop ~= c.shop then I.orig[li], o = nil, nil end  -- the element now holds another cell
    c.forced = o ~= nil and c.pat == IC.PAT_Q
    if c.shop ~= nil and mgr ~= nil then
        local ok, b = pcall(ICON.unit_bits, mgr, c.shop)
        if ok and b ~= nil then c.bought = has_bit(b, BOUGHT_BIT) end
    end
    if c.seal ~= nil and c.seal ~= 0 then
        if S.imd.ctl_state ~= nil then  -- the item's play state: DISABLE = still sealed
            local ok, ps = pcall(function()
                local it = gi:get_field(S.ifld.item)
                if ICON.tname(it) ~= IC.ITEM then return nil end
                return S.imd.ctl_state:call(it)
            end)
            if ok then c.ps = clean(ps, IC.STR_MAX) end
        end
        c.sealed = c.ps == nil or c.ps == IC.SEALED_STATE  -- unreadable state: counted as sealed
    end
    return c
end

function ICON.note(c, act, why, wp, sum)
    local I = S.icon
    local atlas = nil
    if c.atlas ~= nil then atlas = c.atlas == IC.ATLAS_Q and "q" or c.atlas end
    I.ring[#I.ring + 1] = { __order = IC.DEC_ORDER, seq = I.seq, t = sum.t, src = sum.src, shop = c.shop, li = c.li,
                            act = act, why = why, pat = c.pat, pat_to = wp, atlas = atlas, sealed = c.sealed,
                            list_out = sum.list_out, phase = sum.phase, kind = c.kind }
    I.seq = I.seq + 1
    if #I.ring > IC.RING_CAP then table.remove(I.ring, 1); I.truncated = true end
end

function ICON.fault(where, err)
    local I = S.icon
    I.state, I.why = "faulted", where
    if err ~= nil then I.c.errors = I.c.errors + 1; I.last_error = short(where, err) end
    pcall(emit, { kind = "icon", decision = "faulted", reason = where })
end

-- the pattern setter, read back. Returns true, or false + "pattern"
function ICON.write_pat(tex, wp)
    S.imd.set_pat:call(tex, wp)
    if u32(ICON.num(S.imd.get_pat:call(tex))) ~= wp then return false, "pattern" end
    return true
end

-- Mod swap: the texture's UV sequence holder path (nil = none)
function ICON.uvs_path(tex)
    local h = S.imd.tx_uvs:call(tex)
    if h == nil then return nil end
    return clean(S.imd.res_path:call(h), IC.PATH_MAX)
end

-- Mod swap, per frame (no allocation): does the texture still use the "?" atlas holder?
function ICON.uvs_q(tex)
    local h = S.imd.tx_uvs:call(tex)
    return h ~= nil and S.imd.res_path:call(h) == IC.ATLAS_Q
end

-- Mod swap: a holder set, read back by its resource path. Returns true, or false + "uv_sequence"
function ICON.write_uvs(tex, h, path)
    S.imd.set_uvs:call(tex, h)
    if ICON.uvs_path(tex) ~= path then return false, "uv_sequence" end
    return true
end

-- the swap onto our "?" atlas from a non-0 UV sequence (set_UVSequenceNo, nopin, optional SEQ group), read back by
-- get_UVSequenceNo. Returns true, or false + "uv_sequence_no"
function ICON.write_seq(tex, v)
    S.imd.set_seq:call(tex, v)
    if u32(ICON.num(S.imd.get_seq:call(tex))) ~= v then return false, "uv_sequence_no" end
    return true
end

-- can a swap also move a non-0 UV sequence to 0 (the verified SEQ group, icon_other_atlas "swap")?
function ICON.seq_ok() return S.imd.set_seq ~= nil and S.icon.other_mode == "swap" end

-- the icon block's seq state: off (no swap mode) / armed / unverified (seq_why)
function ICON.seq_state()
    if S.icon.other_mode ~= "swap" then return "off" end
    return S.imd.set_seq ~= nil and "armed" or "unverified"
end

-- does this element's swap record carry a non-0 original UV sequence (the per-frame check then keeps sequence 0)?
function ICON.seq_swapped(c)
    local r = c.swap
    return r ~= nil and r.seq ~= nil and r.seq ~= 0
end

-- remember what the per-frame check must keep (plain data per list index)
function ICON.want(c, wp)
    local I = S.icon
    local pat = nil
    if wp ~= nil or c.forced or c.swap ~= nil then pat = IC.PAT_Q end  -- a swapped element: always 13
    I.want[c.li] = { shop = c.shop, pat = pat, uvs = c.swap ~= nil or nil, seq0 = ICON.seq_swapped(c) or nil }
    I.want_keys[#I.want_keys + 1] = c.li
end

function ICON.clear_wants()
    local I = S.icon
    for k in pairs(I.want) do I.want[k] = nil end
    for i = #I.want_keys, 1, -1 do I.want_keys[i] = nil end
    local T = I.tier                                     -- the tiers' wants too (rebuilt by the same full passes)
    for k in pairs(T.w) do T.w[k] = nil end
    for i = #T.keys, 1, -1 do T.keys[i] = nil end
end
