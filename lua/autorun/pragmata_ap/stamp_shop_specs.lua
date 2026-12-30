--
-- pragmata_ap.stamp_shop_specs -- the verified game methods (SPECS, with code pins) and instance fields
-- (FIELDS) the Stamp Club shop feature uses. Data only; core.verify_method / verify_field check them.
--

local core = require("pragmata_ap.stamp_shop_core")
local UI, GRID, GRIDINFO, INFO, APPTEXT, INV = core.UI, core.GRID, core.GRIDINFO, core.INFO, core.APPTEXT, core.INV
local SM, UNIT, IC, SPECS, FIELDS, fill = core.SM, core.UNIT, core.IC, core.SPECS, core.FIELDS, core.fill

-- Verified methods. pin = the code pointer of the supported game build; a method whose live pointer differs is
-- not hooked. The icon-part methods follow the base set below.
fill(SPECS, {
    can_unlock = { key = "can_unlock", type = UI, name = "canUnlock", params = {}, ret = "System.Boolean",
                   pin = 0x145650E60 },
    purchase   = { key = "purchase", type = UI, name = "purchase", params = { "System.UInt32" },
                   ret = "System.Boolean", pin = 0x145651F50 },
    sel_info   = { key = "sel_info", type = GRID, name = "get_SelectedInfo", params = {}, ret = GRIDINFO,
                   pin = 0x1463C1C00 },
    qty        = { key = "qty", type = INV, name = "getItemQuantity", params = { "System.UInt32" },
                   ret = "System.Int32", pin = 0x140291DD0 },
    find       = { key = "find", type = SM, name = "findUnit", params = { "System.UInt32" }, ret = UNIT,
                   pin = 0x144F138F0 },
    info_setup = { key = "info_setup", type = INFO, name = "setup", params = { "System.UInt32", "System.Boolean" },
                   ret = "System.Void", pin = 0x14554B590 },
    set_str    = { key = "set_str", type = APPTEXT, name = "setMessageString", params = { "System.String" },
                   ret = "System.Void", pin = 0x1402C1170 },
    -- Icon part. The per-frame hooks ic_board / ic_bonus (ui5132.updateBoard / updateBonus) have the
    -- signature "() -> Void", the same as setupItemInfo.
    ic_setup   = { key = "ic_setup", type = UI, name = "setupItemInfo", params = {}, ret = "System.Void",
                   pin = 0x14554AE80 },
    ic_phase   = { key = "ic_phase", type = UI, name = "changePhase", params = { "app.gui.ui5132.Phase" },
                   ret = "System.Void", pin = 0x140BBFD40 },
    ic_board   = { key = "ic_board", type = UI, name = "updateBoard", params = {}, ret = "System.Void",
                   pin = 0x140C181E0 },
    ic_bonus   = { key = "ic_bonus", type = UI, name = "updateBonus", params = {}, ret = "System.Void",
                   pin = 0x1472C5460 },
    get_pat    = { key = "get_pat", type = IC.TEX, name = "get_UVPatternNo", params = {}, ret = "System.UInt32",
                   pin = 0x14655B300 },
    get_seq    = { key = "get_seq", type = IC.TEX, name = "get_UVSequenceNo", params = {}, ret = "System.UInt32",
                   pin = 0x145F2B4C0 },
    set_pat    = { key = "set_pat", type = IC.TEX, name = "set_UVPatternNo", params = { "System.UInt32" },
                   ret = "System.Void", pin = 0x1469621B0 },
    -- the Mod swap (set_UVSequence); the holder type is get_UVSequence's return type
    set_uvs    = { key = "set_uvs", type = IC.TEX, name = "set_UVSequence",
                   params = { "via.uvsequence.UVSequenceResourceHolder" }, ret = "System.Void", pin = 0x146962130 },
    ctl_state  = { key = "ctl_state", type = IC.CTL, name = "get_PlayState", params = {}, ret = "System.String",
                   pin = 0x145CD75B0 },
    tx_uvs     = { key = "tx_uvs", type = IC.TEX, name = "get_UVSequence", params = {},
                   ret = "via.uvsequence.UVSequenceResourceHolder", pin = 0x146962090 },
    res_path   = { key = "res_path", type = IC.RES, name = "get_ResourcePath", params = {}, ret = "System.String",
                   pin = 0x146D98220 },
})
-- set_UVSequenceNo: some tier icons (Triple Bingo) are on ui0150_UVS.uvs UV sequence 1, so the "?" needs our
-- holder + sequence 0 + pattern 13. Same signature as set_UVPatternNo(System.UInt32) -> System.Void.
-- Optional (IC.SEQ_KEYS, with the swap): unverified = a non-0 sequence stays skipped (other_sequence).
-- verify_method also supports unpinned specs (nopin).
SPECS.set_seq = { key = "set_seq", type = IC.TEX, name = "set_UVSequenceNo", params = { "System.UInt32" },
                  ret = "System.Void", pin = 0x146962140 }
SPECS.thumb_upd = { key = "thumb_upd", type = INFO, name = "updateCurrentItemThumbnail", params = { "System.UInt32" },
                    ret = "System.Void", pin = 0x14554BA20 }
SPECS.thumb_hide = { key = "thumb_hide", type = INFO, name = "hideDetailThumbnailType", params = {},
                     ret = "System.Void", pin = 0x146BBBC20 }

-- Verified instance fields: read with obj:get_field(name).
fill(FIELDS, {
    board_gui = { owner = UI, name = "_BoardGui", type = GRID },
    info_gui  = { owner = UI, name = "_InfoGui", type = INFO },
    target    = { owner = GRIDINFO, name = "TargetId", type = "System.UInt32" },
    header    = { owner = INFO, name = "_TxtHeader", type = APPTEXT },
    body      = { owner = INFO, name = "_TxtBody", type = APPTEXT },
    -- icon part; prefix = the declared type is a generic instance, its full name is matched by prefix
    phase     = { owner = UI, name = "_CurrentPhase", type = "app.gui.ui5132.Phase" },
    list_out  = { owner = UI, name = "IsListOutAnimation", type = "System.Boolean" },
    grid_ctrl = { owner = GRID, name = "_GridCtrl", type = IC.GRIDCTL, prefix = true },
    tex_icon  = { owner = GRIDINFO, name = "_TexIcon", type = IC.TEX },
    item      = { owner = GRIDINFO, name = "_Item", type = IC.ITEM },
    seal_id   = { owner = GRIDINFO, name = "SealId", type = "System.UInt32" },
    board_id  = { owner = UI, name = "DispBoardId", type = "System.UInt32" },  -- the displayed board id
    -- bingo tiers
    bonus_gui   = { owner = UI, name = "_BonusGui", type = IC.BONUS },
    bonus_list  = { owner = IC.BONUS, name = "ListCtrl", type = IC.FLUENT, prefix = true },
    tier_tex    = { owner = IC.LISTINFO, name = "TexIcon", type = IC.TEX },
    tier_target = { owner = IC.LISTINFO, name = "TargetId", type = "System.UInt32" },
    -- the detail-panel picture
    thumb_tex_id  = { owner = INFO, name = "_ThumbnailTexId", type = "System.UInt32" },
    thumb_passive = { owner = INFO, name = "_IsPassiveSkill", type = "System.Boolean" },
    hide_common   = { owner = "app.InGameShopManager", name = "_CommonHideSetting",
                      type = "app.InGameShopCommonHideSetting" },
    hide_thumb    = { owner = "app.InGameShopCommonHideSetting", name = "_ThumbnailSetting",
                      type = "app.InGameShopThumbnailSetting" },
    image_hash    = { owner = "app.InGameShopThumbnailSetting", name = "_ImageHash", type = "System.UInt32" },
})
