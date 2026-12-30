--
-- pragmata_ap.stamp_shop_thumb -- the detail-panel picture: the game's hidden-item picture for unbought AP
-- cells and tiers (rewrites one hook argument, read back, never skips the original).
--

local core = require("pragmata_ap.stamp_shop_core")
local INFO, IC, ICON, THUMB, S, clock = core.INFO, core.IC, core.ICON, core.THUMB, core.S, core.clock
local ms, short, u32, low32, emit, storage = core.ms, core.short, core.u32, core.low32, core.emit, core.storage
local class_of, singleton = core.class_of, core.singleton

-- Detail-panel picture. For an unbought AP cell (known class, the "?" rule) or an unbought AP bingo tier the info
-- panel shows the game's own hidden-item picture (the cabin system logo) in the hidden layout (no Mod chip).
-- Chain: setup(UInt32 shopId, Boolean bought) -> (normal branch) setupDetailThumbnailType
-- -> setup(TMD, TMD, UInt32 texId) -> updateCurrentItemThumbnail(UInt32 texId) (dedupe on _ThumbnailTexId, then the
-- load request). The bought Boolean = Unit bit 0x01; sealed cells never reach setup(UInt32, Boolean) (they stay
-- vanilla).
-- How: the setup(UInt32, Boolean) PRE (ds_pre, shared with the text display; hooked by this piece itself when the
-- display part is not installed) keeps a want = this panel's address for such an entry (always cleared first and
-- cleared again in its POST: the want lives inside one setup call). The PRE of updateCurrentItemThumbnail for that
-- panel consumes it: hideDetailThumbnailType() on the panel (the panel half of the game's own hidden branch: play
-- state #0x550 + _IsPassiveSkill = false; read back), then args[3] (the texId, r8) = the hide picture id (read
-- back). The hide id is read once per boot from the app.InGameShopManager singleton
-- (_CommonHideSetting._ThumbnailSetting._ImageHash; expected 1668816047 = tex_07_00_060.tex; a different live value
-- is used and flagged tex_expected false). Its POST checks _ThumbnailTexId == the hide id (the rewrite took).
-- Never SKIP_ORIGINAL; nothing persistent is written, so nothing is restored: the next vanilla focus runs the
-- game's normal branch (other texId: reloaded).
-- Only active while the icon part is armed, with its own optional install group (THUMB_KEYS + THUMB_FIELDS +
-- sdk.to_ptr): unverified = only this piece off, never the text display or the icon part; a readback mismatch =
-- "faulted", a Lua error = "error" (own pcalls), only this piece off. configure icon_thumb = false: off. Block
-- icon.thumb.
-- ---------------------------------------------------------------------------
-- The detail-panel picture (after SPECS): the game's hidden-item picture for unbought AP cells / tiers
-- ---------------------------------------------------------------------------
function THUMB.on()
    local s = S.icon.thumb.state
    return s == "armed" and ICON.active()
end

-- this piece stops (the text display and the icon part go on); the want goes
function THUMB.off(state, why)
    local TH = S.icon.thumb
    TH.state, TH.why = state, why
    TH.want_info, TH.want_shop = nil, nil
    if state == "error" then TH.c.errors = TH.c.errors + 1 end
    pcall(emit, { kind = "icon", decision = "thumb_off", reason = why })
end

-- a readback mismatch: counted, this piece "faulted". Returns nil
function THUMB.readback(what)
    local TH = S.icon.thumb
    TH.c.readback_fail = TH.c.readback_fail + 1
    THUMB.off("faulted", "readback_" .. what)
end

-- e = the file entry of the focused shop id (nil = none), bought = the setup's Boolean (low 32 bits; nil =
-- unreadable). Returns nil (a want) or the skip reason. The "?" rule: a cell needs a known AP class, a tier none.
function core.thumb_decide(e, bought)
    if e == nil then return "no_entry" end
    if bought == nil then return "bought_unknown" end
    if bought % 256 ~= 0 then return "bought" end
    if e.kind == "cell" and class_of(e.flags) == nil then return "unknown_class" end
    return nil
end

-- the common hide picture id, read once per boot (app.InGameShopManager._CommonHideSetting._ThumbnailSetting.
-- _ImageHash, runtime type checks), or nil + why (then no rewrite; read again at the next want)
function THUMB.tex()
    local TH = S.icon.thumb
    if TH.tex ~= nil then return TH.tex end
    local mgr = singleton(IC.SHOPMGR)
    if mgr == nil then return nil, "no_shop_manager" end
    local ch = mgr:get_field(S.ifld.hide_common)
    if ICON.tname(ch) ~= "app.InGameShopCommonHideSetting" then return nil, "common_hide" end
    local ts = ch:get_field(S.ifld.hide_thumb)
    if ICON.tname(ts) ~= "app.InGameShopThumbnailSetting" then return nil, "thumbnail_setting" end
    local v = u32(ICON.num(ts:get_field(S.ifld.image_hash)))
    if v == nil or v == 0 then return nil, "image_hash" end
    TH.tex, TH.tex_expected, TH.tex_why = v, v == IC.HIDE_TEX, nil
    return v
end

-- setup(UInt32 shopId, Boolean bought) PRE (from ds_pre, in its own pcall): the want for this call, or none
function THUMB.pre(args)
    local TH = S.icon.thumb
    TH.want_info, TH.want_shop = nil, nil  -- never a want left by an earlier focus
    TH.c.setups = TH.c.setups + 1
    local d = S.data
    if d == nil then TH.c.skipped_no_data = TH.c.skipped_no_data + 1; return end
    local shop = low32(S.sdk.to_int64(args[3]))
    local why = core.thumb_decide(shop ~= nil and d.by_id[shop] or nil, low32(S.sdk.to_int64(args[4])))
    if why ~= nil then
        local k = "skipped_" .. why
        if TH.c[k] ~= nil then TH.c[k] = TH.c[k] + 1 end
        return
    end
    local tex, twhy = THUMB.tex()
    if tex == nil then TH.tex_why = twhy; TH.c.skipped_tex_unknown = TH.c.skipped_tex_unknown + 1; return end
    local addr = S.sdk.to_int64(args[2])
    if type(addr) ~= "number" or addr == 0 then TH.c.skipped_no_panel = TH.c.skipped_no_panel + 1; return end
    TH.want_info, TH.want_shop = addr, shop
    TH.c.wants = TH.c.wants + 1
end

-- updateCurrentItemThumbnail(UInt32 texId) PRE for the wanted panel: the want is consumed (one per setup call);
-- hideDetailThumbnailType() (read back: _IsPassiveSkill false), then args[3] = the hide id (read back); the POST
-- checks _ThumbnailTexId. Never SKIP_ORIGINAL.
function THUMB.upd_pre(args)
    local TH = S.icon.thumb
    local st = storage()
    if st ~= nil then st.ssp_th = nil end  -- never a slot left by an earlier call
    local w = TH.want_info
    if w == nil then return end
    if S.sdk.to_int64(args[2]) ~= w then TH.c.skipped_other_panel = TH.c.skipped_other_panel + 1; return end
    local shop, tex = TH.want_shop, TH.tex
    TH.want_info, TH.want_shop = nil, nil
    local from = low32(S.sdk.to_int64(args[3]))
    local info = S.sdk.to_managed_object(args[2])
    if info == nil or ICON.tname(info) ~= INFO or tex == nil then
        TH.c.skipped_no_panel = TH.c.skipped_no_panel + 1
        return
    end
    S.imd.thumb_hide:call(info)  -- the hidden layout: no Mod chip (type 0 and not passive)
    if info:get_field(S.ifld.thumb_passive) ~= false then return THUMB.readback("passive_skill") end
    args[3] = S.sdk.to_ptr(tex)                          -- the texId (r8): the hide picture
    if low32(S.sdk.to_int64(args[3])) ~= tex then return THUMB.readback("tex_arg") end
    TH.c.rewritten = TH.c.rewritten + 1
    TH.last = { __order = IC.THUMB_LAST, t = ms(clock()), shop = shop, from = from, tex = tex, applied = false }
    if st ~= nil then st.ssp_th = { info = info, tex = tex } end
end

-- its POST: the original stored our id in _ThumbnailTexId (the rewrite took; also its own dedupe path)
function THUMB.check(x)
    local TH = S.icon.thumb
    if u32(ICON.num(x.info:get_field(S.ifld.thumb_tex_id))) ~= x.tex then return THUMB.readback("tex_id") end
    TH.c.applied = TH.c.applied + 1
    if TH.last ~= nil then TH.last.applied = true end
end

function THUMB.hpre(args)
    if THUMB.on() then
        local t0 = clock()
        local ok, err = pcall(THUMB.upd_pre, args)
        if not ok then THUMB.off("error", short("thumb_upd_pre", err)) end
        IC.tadd("thumb_upd", t0)
    end
    return S.co
end

function THUMB.hpost(retval)
    local st = storage()
    local x = st ~= nil and st.ssp_th or nil
    if x == nil then return retval end
    st.ssp_th = nil
    if THUMB.on() then
        local t0 = clock()
        local ok, err = pcall(THUMB.check, x)
        if not ok then THUMB.off("error", short("thumb_upd_post", err)) end
        IC.tadd("thumb_upd_post", t0)
    end
    return retval
end

-- the sub-block icon.thumb (always on with the icon part; bounded)
function ICON.thumb_block()
    local TH = S.icon.thumb
    local counters = { __order = IC.THUMB_COUNTERS }
    for _, n in ipairs(IC.THUMB_COUNTERS) do counters[n] = TH.c[n] end
    return { __order = IC.THUMB_ORDER, state = TH.state, why = TH.why, tex = TH.tex, tex_expected = TH.tex_expected,
             tex_why = TH.tex_why, last = TH.last, counters = counters }
end
