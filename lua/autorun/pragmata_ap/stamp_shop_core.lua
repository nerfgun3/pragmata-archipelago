--
-- pragmata_ap.stamp_shop_core -- shared constants, state and helpers of the Stamp Club shop feature.
-- Owns the state table S and the IC / ICON / THUMB tables; the other stamp_shop_* modules attach their
-- functions to these tables and are loaded by pragmata_ap.stamp_shop. Pure data and small helpers only.
--

local core = {}

local SCHEMA        = "pragmata.stamp_shop_status/1"
local FILE_PATH     = "pragmata_ap/stamp_shop.json"
local FILE_SCHEMA   = "pragmata.stamp_shop/1"
local FILE_PERIOD   = 1.0        -- s between file reads / reserve recomputes
local FILE_MAX_READ = 1048576    -- bytes; larger = invalid
local FILE_MAX_AGE  = 300  -- s; written_at missing / older = runner gone = vanilla (same as stamp_gate KEYS_MAX_AGE)
local ENTRY_CAP     = 4096
local LIST_CAP      = 64         -- cell ids read per bingo entry
local COIN_ID       = 701076331  -- Cabin Coin (inventory item)
local BOUGHT_BIT    = 0x01  -- Unit(shop id) StateBits bit = bought / tier reached (same bit as stamp_gate)
local RANK_MAX      = 4096
local RECOMPUTE_IDLE = 10.0  -- s between reserve recomputes while the club is not in use
local CLUB_ACTIVE_S = 30.0  -- s after the last club hook call that still count as "club in use"
local COINS_MAX     = 4096
local ITEM_MAX, PLAYER_MAX = 28, 20
local ITEM_RAW_MAX  = 120        -- chars of the item name kept before item_name() fits it to ITEM_MAX
-- AP text-client class colors (progression plum, useful slate blue, filler cyan, trap salmon); lowercase rrggbb
-- as in the shop's own strings (<COLOR ff9600>)
local CLASS_COLOR   = { Progression = "af99ef", Useful = "6d8be8", Filler = "00eeee", Trap = "fa8072" }
local SEP           = " - "  -- ASCII: U+00B7 is in no English game string (font coverage is not guaranteed)
local NO_ITEM, NO_INFO = "AP item", "Archipelago item"
local TOAST_GAP     = 3.0        -- s between two overlay rows
local TOAST_MAX     = 90         -- chars of one overlay row
local OVERLAY_MOD   = "pragmata_ap.ap_notify_overlay"
local OVERLAY_LINES = 8  -- same as ap_notify_overlay LINES_MAX
local RING_CAP      = 64
local SHOWN_EVENTS  = 8  -- display events per boot (first distinct shop ids); counters count all
local MAX_ERR       = 120
local U32, TWO32    = 4294967295, 4294967296

local UI, GRID = "app.gui.ui5132", "app.gui.InGameShopBoardGridGui"
local GRIDINFO = "app.gui.InGameShopBoardGridGui.GridInfo"
local INFO, APPTEXT = "app.InGameShopItemInformationGui", "app.gui.AppText"
local INV, SM, UNIT = "app.InventoryManager", "app.StateManager", "app.StateManager.Unit"

-- Icon part constants (one table: the main chunk stays well below Lua's 200 locals)
local IC = {
    PAT_Q = 13,  -- pattern of the vanilla "?" in ATLAS_Q
    -- the "?" atlas; Mod cells use ui0161_UVS.uvs, where 13 is another Mod icon
    ATLAS_Q = "UI/Asset/ui0100/texture/shop_icon_UVS.uvs",
    PHASE_BOARD = 7, PHASE_BONUS = 8,  -- ui5132.Phase BoardControl / BonusControl
    WRITE_PHASE = { [6] = true, [7] = true, [8] = true },  -- ListControl 6 / 7 / 8: full passes
    OPEN_MIN = 1, OPEN_MAX = 20,  -- the other open phases (1..5, StampAnim 9 .. RewardTutorial 20): restore only
    PHASE_CLOSE = 21,  -- Close: the swapped Mod cells get their holders back
    CELL_CAP = 32,  -- GridInfos read per board (boards are 3x3 / 4x4)
    RING_CAP = 24, STR_MAX = 48, PATH_MAX = 96, ATLAS_CAP = 8,
    RESCAN_GAP = 10,  -- frames between two per-frame re-scans caused by a changed cell at a list index
    QUICK = true,  -- the quick path (ICON.quick_ok); false = every trigger runs a full pass (kill switch)
    DEFER_S = 0.15,  -- s after the last quick trigger until the deferred full pass (debounce) ...
    DEFER_MAX_S = 0.6,  -- ... but never later than this after the first pending trigger
    PHASE_RING_CAP = 32,  -- changePhase POST calls kept (icon.phase_ring)
    PHASE_ORDER = { "t", "ph", "mode", "ms" },
    PERF_ROW = { "n", "total_ms", "max_ms" },
    PERF_FULL = { setup = "full_setup", phase = "full_phase", frame = "full_frame", deferred = "full_deferred" },
    PERF_QUICK = { setup = "quick_setup", phase = "quick_phase" },
    PERF_ORDER = { "full_setup", "full_phase", "full_frame", "full_deferred", "quick_setup", "quick_phase", "frame",
                   "display_pre", "display_post", "thumb_pre", "thumb_upd", "thumb_upd_post", "can_unlock_pre",
                   "can_unlock_post", "poll", "block" },
    SEALED_STATE = "DISABLE",  -- play state of the sealed cell's item
    TEX = "via.gui.Texture", CTL = "via.gui.Control", RES = "via.ResourceHolder", ITEM = "via.gui.SelectItem",
    LIST = "System.Collections.Generic.List`1", GRIDCTL = "app.gui.ScrollGridController`1",
    INFO_LIST = "<InfoList>k__BackingField",  -- declared on the generic base app.gui.ScrollCtrlBase`1
    UVS_KEYS = { "set_uvs" },  -- the Mod cell swap (else Mod cells are skipped)
    UVS_RES = "via.uvsequence.UVSequenceResource",  -- our own "?" holder (sdk.create_resource; native
    UVS_HOLDER = "via.uvsequence.UVSequenceResourceHolder",  -- type name, like the mesh resource elsewhere)
    SWAP_CAP = 11,  -- swapped elements at once: 8 Mod cells + a board's 3 tiers (per-frame bound)
    OTHER_MODES = { swap = true, skip = true },
    SWAP_ORDER = { "shop", "li", "kind", "cls", "path", "seq", "pat", "held", "t", "how", "back" },
    WRITE_KEYS = { "ic_setup", "ic_phase", "get_pat", "get_seq", "set_pat", "tx_uvs", "res_path", "find" },
    FRAME_KEYS = { "ic_board", "ic_bonus" },  -- the per-frame re-check
    STATE_KEYS = { "ctl_state" },  -- the sealed cells' play state (optional)
    FIELD_KEYS = { "board_gui", "target", "phase", "list_out", "grid_ctrl", "tex_icon", "item", "seal_id",
                   "board_id" },
    COUNTERS = { "passes", "passes_restore_only", "passes_no_data", "passes_off_phase", "list_errors", "cells",
                 "written", "write_deferred", "rewritten", "already", "restored",
                 "pattern_restored", "other_atlas", "frames", "frame_checks", "frame_fixes",
                 "frame_rescans", "frame_foreign", "passes_quick", "quick_checks", "quick_fixes",
                 "deferred_passes", "swaps", "swap_reapplied", "swap_fixes", "swap_restored",
                 "swap_dropped", "skipped_swap_unavailable", "skipped_swap_cap",
                 "skipped_bought", "skipped_bought_unknown", "skipped_unknown_class", "skipped_no_entry",
                 "skipped_no_data", "skipped_not_cell", "skipped_sealed", "skipped_unreadable",
                 "skipped_other_sequence", "skipped_other_atlas",
                 "skipped_not_gridinfo", "skipped_not_texture", "readback_fail", "errors" },
    BLOCK_ORDER = { "state", "why", "sealed", "other_atlas_mode", "frame",
                    "frame_why", "wrote", "swap", "swap_why", "swapped",
                    "swap_last", "seq", "seq_why", "tiers", "thumb", "phase_ring",
                    "list_why", "other_atlases", "counters", "last_pass", "last_error",
                    "next_seq", "truncated", "decisions" },
    PASS_ORDER = { "t", "src", "mode", "phase", "list_out", "cells", "tiers", "write", "keep", "restore", "skip" },
    DEC_ORDER = { "seq", "t", "src", "shop", "li", "act", "why", "pat", "pat_to", "atlas", "sealed",
                  "list_out", "phase", "kind" },
}
IC.SEQ_KEYS = { "set_seq" }
IC.THUMB_KEYS = { "thumb_upd", "thumb_hide" }
IC.THUMB_FIELDS = { "thumb_tex_id", "thumb_passive", "hide_common", "hide_thumb", "image_hash" }
IC.SHOPMGR, IC.HIDE_TEX = "app.InGameShopManager", 1668816047  -- the expected common hide picture id
IC.THUMB_COUNTERS = { "setups", "wants", "rewritten", "applied", "expired", "skipped_bought",
                      "skipped_bought_unknown", "skipped_no_entry", "skipped_unknown_class", "skipped_no_data",
                      "skipped_tex_unknown", "skipped_no_panel", "skipped_other_panel", "readback_fail", "errors" }
IC.THUMB_ORDER = { "state", "why", "tex", "tex_expected", "tex_why", "last", "counters" }
IC.THUMB_LAST = { "t", "shop", "from", "tex", "applied" }
IC.BONUS, IC.LISTINFO = "app.InGameShopBoardBonusGui", "app.InGameShopBoardBonusGui.ListInfo"
IC.FLUENT = "app.gui.FluentListController`1"
IC.TIER_CAP = 8  -- ListInfos read per board (3 tiers per board: 15 tier ids / 5 boards)
IC.TIER_FAIL_MAX = 3  -- consecutive failed reads (full passes, settled list) that switch tiers off
IC.TIER_FIELDS = { "bonus_gui", "bonus_list", "tier_tex", "tier_target" }
IC.TIER_COUNTERS = { "reads", "read_fails", "tiers", "targets", "written", "rewritten", "already",
                     "write_deferred", "swaps", "restored", "pattern_restored", "frame_checks",
                     "frame_fixes", "skipped_bought", "skipped_bought_unknown", "skipped_no_entry", "skipped_no_data",
                     "skipped_not_tier", "skipped_unreadable", "skipped_other_sequence", "skipped_other_atlas",
                     "skipped_swap_unavailable", "skipped_swap_cap", "skipped_not_listinfo", "skipped_not_texture",
                     "readback_fail", "errors" }
IC.TIER_ORDER = { "state", "why", "first_fail", "fails", "wanted", "swapped", "chain", "first", "counters",
                  "last_error" }
IC.TIER_ROW = { "li", "shop", "entry", "bought", "atlas", "pat", "seq" }
IC.CHAIN_ORDER = { "bonus", "ctrl", "list", "elem", "n" }

-- Late-bound tables: ICON and THUMB are filled by the icon modules; SPECS and FIELDS by stamp_shop_specs.
local ICON, THUMB = {}, {}
local SPECS, FIELDS = {}, {}
local function fill(dst, src) for k, v in pairs(src) do dst[k] = v end end

-- Same as the red_gate_sync / outfit_unlock FIELDS (REField offset = TDB offset + 0x10).
local UNIT_FIELDS = { { key = "hash", name = "Hash", offset = 0x10 },
                      { key = "bits", name = "StateBits", offset = 0x14 } }

-- Stamp shop ids: 66 cell shop_item_id + 15 bingo tier reward_item_id, same as stamp_gate CELL_IDS / TIER_IDS and
-- the catalog build. tests/test_stamp_shop_lua.py keeps them in sync.
local CELL_IDS = { 200705387, 219388818, 333122050, 356051457, 366073468, 381684974, 557148559, 576830109, 613927672,
    721719092, 866628003, 897453041, 903493621, 965086498, 968151339, 971153301, 979991955, 986598622, 1039425231,
    1176481911, 1221217244, 1239936030, 1297405371, 1469547792, 1482617651, 1490041168, 1496223635, 1564015563,
    1685615129, 1695047997, 1798192645, 1858989822, 1880317575, 2017460878, 2041117096, 2125415721, 2139373739,
    2263433746, 2362492429, 2481250673, 2722397831, 2725083881, 2819452367, 2844172236, 2849766164, 2884830879,
    2900974600, 2932755518, 2944706308, 2972313164, 3082748217, 3218651586, 3272249625, 3307769399, 3409470610,
    3435362708, 3648932492, 3736728228, 3845344863, 3850366568, 3868049696, 3874593843, 4092418926, 4174632782,
    4209966062, 4274713338 }
local TIER_IDS = { 2186558575, 1154240407, 3089057011, 3885236782, 4163032209, 3348214148, 300317150, 2846760165,
    3018886873, 2540123991, 4231409943, 4288506889, 4119417385, 1366827453, 3696928684 }
local function set_of(l) local s = {} for _, v in ipairs(l) do s[v] = true end return s end
local CELL, TIER = set_of(CELL_IDS), set_of(TIER_IDS)

local COUNTERS = { "polls", "file_loads", "recomputes", "unit_missing", "presses", "allowed", "refused",
                   "pass_no_data", "pass_sel_unknown", "pass_tier", "pass_unknown_id", "pass_coins_unknown",
                   "pass_reserved_cell", "pass_coins_zero", "pass_nothing_reserved", "pass_surplus",
                   "read_errors", "purchases", "leaks", "toasts", "displayed",
                   "display_failed", "hook_errors" }
local EVENT_ORDER = { "seq", "t", "kind", "shop_id", "decision", "reason", "coins", "reserve", "first", "n", "text" }
local BLOCK_ORDER = { "schema", "enabled", "reserve", "reserve_why", "leak_hook", "display", "display_why",
                      "color", "boot_id", "pins", "file_error", "file", "reserve_now", "held", "counters",
                      "last_refusal",
                      "last_display", "perf", "icon", "last_error", "next_seq", "truncated", "events" }
local FILE_ORDER = { "slot", "seed", "written_at", "coins_found", "entries", "cells", "tiers", "refused",
                     "scout_complete", "with_text" }
local RNOW_ORDER = { "reserve", "coins_found", "first", "first_rank", "first_kind", "unit_reads", "unit_missing", "t" }
local LAST_ORDER = { "t", "shop_id", "coins", "reserve", "first", "text" }
local DISP_ORDER = { "t", "shop_id", "header", "body" }

-- ---------------------------------------------------------------------------
-- State (plain data only)
-- ---------------------------------------------------------------------------
local S = { enabled = false, want_reserve = false, want_display = false, attempted = false,
            reserve = "off", reserve_why = nil, display = "off", display_why = nil, leak_hook = "off",
            color = { header = true, body = true },
            sdk = nil, thread = nil, co = nil, false_ptr = nil, md = {}, ufld = nil, fld = {}, pins = {}, env = {},
            last_error = nil, file_error = "not_loaded", file_text = nil, file_parsed = nil, file_parse_err = nil,
            file_written = nil, file_t = nil, file_tag = nil, data = nil, R = nil, held = nil, dirty = false,
            held_base = nil, spent = 0, club_t = nil,
            toast_t = nil, last_refusal = nil, last_display = nil, shown = {}, shown_n = 0, seq = 0, ring = {},
            truncated = false, counters = {},
            -- icon part: verified methods / fields / unit fields, independent of the reserve part
            want_icon = false, imd = {}, ifld = {}, iufld = nil,
            icon = { state = "off", why = nil, sealed = true, wrote = false,
                     list_why = nil, last_error = nil, last_pass = nil, seq = 0, ring = {},
                     truncated = false, done = {}, orig = {},
                     frame = "off", frame_why = nil,
                     want = {}, want_keys = {}, rr = 0, other_mode = "skip",
                     want_board = nil, rescan = false, pass_frame = 0,
                     -- quick path / deferred pass: last full pass data, pending deferral (clock s), last pass
                     -- mode, frame_store address cache, phase ring, perf
                     quick_data = nil, defer_due = nil, defer_first = nil, pass_mode = nil, ui_addr = nil,
                     phase_ring = {}, perf = {},
                     atlases = {}, atlas_n = 0,
                     -- the Mod swap: our own "?" holder (qh: nil = not tried, false = failed) and the
                     -- swapped elements by texture address (each keeps its original holder)
                     qh = nil, qh_why = nil, swap = {}, swap_n = 0, swap_last = nil, swap_why = nil, pass_n = 0,
                     frame_sum = { t = 0, src = "frame" }, c = {} } }
for _, n in ipairs(COUNTERS) do S.counters[n] = 0 end
for _, n in ipairs(IC.COUNTERS) do S.icon.c[n] = 0 end
for _, n in ipairs(IC.PERF_ORDER) do S.icon.perf[n] = { n = 0, total = 0, max = 0 } end  -- seconds (clock)
-- The bingo tier part: per tier list index w = per-frame wants, keys = their indices, orig = { shop, pat }
-- a write replaced, done / last = the write log.
S.icon.tier = { want = true, state = "off", why = nil, first_fail = nil, fails = 0, ok = false, w = {},
                keys = {}, rr = 0, orig = {}, done = {}, chain = nil, first = nil, c = {} }
for _, n in ipairs(IC.TIER_COUNTERS) do S.icon.tier.c[n] = 0 end
-- the detail-panel picture: want_info / want_shop = the panel address + shop id of the setup call in
-- progress (plain numbers, nil outside it); tex = the live hide picture id (read once per boot)
S.icon.thumb = { want = true, state = "off", why = nil, ok = false, want_info = nil, want_shop = nil, tex = nil,
                 tex_expected = nil, tex_why = nil, last = nil, c = {} }
for _, n in ipairs(IC.THUMB_COUNTERS) do S.icon.thumb.c[n] = 0 end

local util = require("pragmata_ap.util")
local clock = util.clock
local function ms(t) return math.floor(t * 1000) end
-- perf timer name += the seconds since t0 (existing numbers only: nothing allocated, nothing that can fault a part)
function IC.tadd(name, t0)
    local p = S.icon.perf[name]
    if p == nil then return end
    local d = clock() - t0
    if d < 0 then d = 0 end
    p.n, p.total = p.n + 1, p.total + d
    if d > p.max then p.max = d end
end
local function short(where, err)
    local ok, m = pcall(function()
        return string.sub((string.gsub(tostring(where) .. ": " .. tostring(err), "[%c\127]", " ")), 1, MAX_ERR)
    end)
    return ok and m or tostring(where)
end
-- integer in [lo, hi] (float or integer subtype), else nil
local function nint(v, lo, hi)
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) or v < lo or v > hi then return nil end
    return v
end
local function u32(v)
    v = nint(v, -2147483648, U32)
    if v == nil then return nil end
    if v < 0 then return v + TWO32 end  -- sign-extended uint read
    return v
end
local function low32(v)  -- hook arg / retval (void*) -> low 32 bits, or nil
    if type(v) ~= "number" or v ~= v or v ~= math.floor(v) then return nil end
    return v % TWO32
end
local function has_bit(v, b) return math.floor(v / b) % 2 == 1 end
local full_name = util.full_name

local function emit(e)
    e.seq, e.__order, e.t = S.seq, EVENT_ORDER, e.t or ms(clock())
    S.seq = S.seq + 1
    S.ring[#S.ring + 1] = e
    if #S.ring > RING_CAP then table.remove(S.ring, 1); S.truncated = true end
end

local function reserve_active() return S.reserve == "armed" end
local function display_active() return S.display == "armed" end

local function fault(part, where, err)
    S.last_error = short(where, err)
    S.counters.hook_errors = S.counters.hook_errors + 1
    if part == "reserve" then S.reserve, S.reserve_why = "faulted", where
    else S.display, S.display_why = "faulted", where end
    pcall(emit, { kind = "fault", reason = where })
end

local function storage()
    local th = S.thread
    if th == nil then return nil end
    local ok, st = pcall(th.get_hook_storage)
    if ok and type(st) == "table" then return st end
    return nil
end

-- printable ASCII without message-tag brackets, trimmed, at most max chars; nil when empty / not a string
local function clean(s, max)
    if type(s) ~= "string" then return nil end
    s = string.gsub(s, "[^\32-\126]", "")
    s = string.gsub(s, "[<>]", "")
    s = string.gsub(string.gsub(s, "^%s+", ""), "%s+$", "")
    if #s > max then s = string.gsub(string.sub(s, 1, max), "%s+$", "") end
    if s == "" then return nil end
    return s
end

-- NetworkItem flags -> class word (bit 0 progression, 1 useful, 2 trap; 0 = filler; nil = unknown)
local function class_of(flags)
    if flags == nil then return nil end
    if has_bit(flags, 1) then return "Progression" end
    if has_bit(flags, 2) then return "Useful" end
    if has_bit(flags, 4) then return "Trap" end
    return "Filler"
end

-- shared by the file loader and the poll
local function data_clear(err) S.data, S.R, S.file_error = nil, nil, err end

local function singleton(name)
    local o = S.sdk.get_managed_singleton(name)
    if o == nil or full_name(o:get_type_definition()) ~= name then return nil end
    return o
end

-- any club hook call: the club is in use; the first after an idle spell recomputes the reserve at once
local function touch_club()
    local now, t = clock(), S.club_t
    if t == nil or now < t or now - t > CLUB_ACTIVE_S then S.dirty = true end
    S.club_t = now
end

local function set_text(info, fname, s)
    local t = info:get_field(fname)
    if t == nil then return false end
    local mstr = S.sdk.create_managed_string(s)
    if mstr == nil then return false end
    S.md.set_str:call(t, mstr)
    return true
end

local function starts(s, p) return type(s) == "string" and string.sub(s, 1, #p) == p end

local function fail(code) error({ code = code }, 0) end
local function code_of(e) return (type(e) == "table" and type(e.code) == "string") and e.code or short("verify", e) end

local function verify_method(sdk_, spec)
    local td = sdk_.find_type_definition(spec.type)
    if full_name(td) ~= spec.type then fail("type_" .. spec.key) end
    local md = td:get_method(spec.name .. "(" .. table.concat(spec.params, ", ") .. ")")
    if md == nil then md = td:get_method(spec.name) end
    if md == nil or md:get_name() ~= spec.name then fail("method_" .. spec.key) end
    local pts = md:get_param_types()
    if md:get_num_params() ~= #spec.params or (#spec.params > 0 and pts == nil) then fail("signature_" .. spec.key) end
    for i, pn in ipairs(spec.params) do
        if full_name(pts[i]) ~= pn then fail("signature_" .. spec.key) end
    end
    if full_name(md:get_return_type()) ~= spec.ret then fail("return_type_" .. spec.key) end
    if md:is_static() ~= false or full_name(md:get_declaring_type()) ~= spec.type then
        fail("signature_" .. spec.key)
    end
    local ok, p = pcall(function() return sdk_.to_int64(md:get_function()) end)
    if not ok or type(p) ~= "number" or p == 0 then fail("fn_nil_" .. spec.key) end
    S.pins[spec.key] = string.format("0x%X", p)
    if spec.pin == nil then
        if spec.nopin ~= true then fail("pin_" .. spec.key) end  -- unpinned only when the spec says so
    elseif p ~= spec.pin then
        fail("pin_" .. spec.key)
    end
    return md
end

local function verify_field(sdk_, key)
    local spec = FIELDS[key]
    local td = sdk_.find_type_definition(spec.owner)
    if full_name(td) ~= spec.owner then fail("type_" .. key) end
    local f = td:get_field(spec.name)
    local ft = f ~= nil and full_name(f:get_type()) or nil
    local type_ok = ft == spec.type
                    or (spec.prefix == true and ft ~= nil and string.sub(ft, 1, #spec.type) == spec.type)
    if f == nil or f:get_name() ~= spec.name or not type_ok or f:is_static() ~= false
            or full_name(f:get_declaring_type()) ~= spec.owner then
        fail("field_" .. spec.name)
    end
    return spec.name
end

local function verify_unit_fields(sdk_)
    local utd = sdk_.find_type_definition(UNIT)
    if full_name(utd) ~= UNIT then fail("unit_type") end
    if utd:is_value_type() ~= false then fail("unit_value_type") end  -- findUnit must return the stored object
    local out = {}
    for _, spec in ipairs(UNIT_FIELDS) do
        local f = utd:get_field(spec.name)
        if f == nil or f:get_name() ~= spec.name or full_name(f:get_declaring_type()) ~= UNIT
                or full_name(f:get_type()) ~= "System.UInt32" or f:is_static() ~= false or f:is_literal() ~= false
                or f:get_offset_from_base() ~= spec.offset then
            fail("field_" .. spec.name)
        end
        out[spec.key] = f
    end
    return out
end

-- the perf block: { n, total_ms, max_ms } per timer (IC.PERF_ORDER; the clock is os.clock, ms resolution on Windows:
-- sums are unbiased, single values are quantised). Built per block call (bounded: 16 rows).
function IC.perf_block()
    local out = { __order = IC.PERF_ORDER }
    for _, name in ipairs(IC.PERF_ORDER) do
        local p = S.icon.perf[name]
        out[name] = { __order = IC.PERF_ROW, n = p.n, total_ms = math.floor(p.total * 1000000 + 0.5) / 1000,
                      max_ms = math.floor(p.max * 1000000 + 0.5) / 1000 }
    end
    return out
end

-- Shared with the other stamp_shop_* modules.
core.SCHEMA, core.FILE_PATH, core.FILE_SCHEMA, core.FILE_PERIOD, core.FILE_MAX_READ =
    SCHEMA, FILE_PATH, FILE_SCHEMA, FILE_PERIOD, FILE_MAX_READ
core.FILE_MAX_AGE, core.ENTRY_CAP, core.LIST_CAP, core.COIN_ID, core.BOUGHT_BIT =
    FILE_MAX_AGE, ENTRY_CAP, LIST_CAP, COIN_ID, BOUGHT_BIT
core.RANK_MAX, core.RECOMPUTE_IDLE, core.CLUB_ACTIVE_S, core.COINS_MAX, core.ITEM_MAX =
    RANK_MAX, RECOMPUTE_IDLE, CLUB_ACTIVE_S, COINS_MAX, ITEM_MAX
core.PLAYER_MAX, core.ITEM_RAW_MAX, core.CLASS_COLOR, core.SEP, core.NO_ITEM =
    PLAYER_MAX, ITEM_RAW_MAX, CLASS_COLOR, SEP, NO_ITEM
core.NO_INFO, core.TOAST_GAP, core.TOAST_MAX, core.OVERLAY_MOD, core.OVERLAY_LINES =
    NO_INFO, TOAST_GAP, TOAST_MAX, OVERLAY_MOD, OVERLAY_LINES
core.RING_CAP, core.SHOWN_EVENTS, core.MAX_ERR, core.U32, core.TWO32 = RING_CAP, SHOWN_EVENTS, MAX_ERR, U32, TWO32
core.UI, core.GRID, core.GRIDINFO, core.INFO, core.APPTEXT = UI, GRID, GRIDINFO, INFO, APPTEXT
core.INV, core.SM, core.UNIT, core.IC, core.ICON = INV, SM, UNIT, IC, ICON
core.THUMB, core.SPECS, core.FIELDS, core.UNIT_FIELDS, core.CELL_IDS = THUMB, SPECS, FIELDS, UNIT_FIELDS, CELL_IDS
core.TIER_IDS, core.CELL, core.TIER, core.COUNTERS, core.EVENT_ORDER = TIER_IDS, CELL, TIER, COUNTERS, EVENT_ORDER
core.BLOCK_ORDER, core.FILE_ORDER, core.RNOW_ORDER, core.LAST_ORDER, core.DISP_ORDER =
    BLOCK_ORDER, FILE_ORDER, RNOW_ORDER, LAST_ORDER, DISP_ORDER
core.S, core.fill, core.clock, core.ms, core.short = S, fill, clock, ms, short
core.nint, core.u32, core.low32, core.has_bit, core.full_name = nint, u32, low32, has_bit, full_name
core.emit, core.reserve_active, core.display_active, core.fault, core.storage =
    emit, reserve_active, display_active, fault, storage
core.clean, core.class_of, core.data_clear, core.singleton, core.touch_club =
    clean, class_of, data_clear, singleton, touch_club
core.set_text, core.starts, core.fail, core.code_of, core.verify_method = set_text, starts, fail, code_of, verify_method
core.verify_field, core.verify_unit_fields = verify_field, verify_unit_fields

return core
