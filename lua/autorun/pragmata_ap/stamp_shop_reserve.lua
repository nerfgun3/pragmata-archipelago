--
-- pragmata_ap.stamp_shop_reserve -- the progression reserve (canUnlock veto, purchase leak detector) and the
-- shop text display (setup hook), plus the poll that refreshes the file data and the reserve.
--

local core = require("pragmata_ap.stamp_shop_core")
local FILE_PERIOD, COIN_ID, BOUGHT_BIT, RECOMPUTE_IDLE, CLUB_ACTIVE_S, COINS_MAX =
    core.FILE_PERIOD, core.COIN_ID, core.BOUGHT_BIT, core.RECOMPUTE_IDLE, core.CLUB_ACTIVE_S, core.COINS_MAX
local TOAST_GAP, TOAST_MAX, OVERLAY_MOD, OVERLAY_LINES, SHOWN_EVENTS, INV =
    core.TOAST_GAP, core.TOAST_MAX, core.OVERLAY_MOD, core.OVERLAY_LINES, core.SHOWN_EVENTS, core.INV
local SM, UNIT, IC, THUMB, SPECS, CELL = core.SM, core.UNIT, core.IC, core.THUMB, core.SPECS, core.CELL
local TIER, LAST_ORDER, DISP_ORDER, S, clock, ms =
    core.TIER, core.LAST_ORDER, core.DISP_ORDER, core.S, core.clock, core.ms
local short, nint, u32, low32, has_bit, full_name =
    core.short, core.nint, core.u32, core.low32, core.has_bit, core.full_name
local emit, reserve_active, display_active, fault, storage, data_clear =
    core.emit, core.reserve_active, core.display_active, core.fault, core.storage, core.data_clear
local singleton, touch_club, set_text, fail, verify_method, verify_field =
    core.singleton, core.touch_club, core.set_text, core.fail, core.verify_method, core.verify_field
local verify_unit_fields = core.verify_unit_fields

-- Cabin Coins in hand, or nil (no inventory / unreadable / out of range)
local function read_coins()
    local inv = singleton(INV)
    if inv == nil then return nil end
    local v = S.md.qty:call(inv, COIN_ID)
    if type(v) ~= "number" and v ~= nil then v = v:get_field("m_value") end   -- boxed
    return nint(v, 0, COINS_MAX)
end

-- Unit StateBits, or nil (absent / wrong type / hash mismatch / unreadable)
local function read_unit(mgr, id)
    local u = S.md.find:call(mgr, id)
    if u == nil then return nil end
    if full_name(u:get_type_definition()) ~= UNIT then return nil end
    if u32(S.ufld.hash:get_data(u)) ~= id then return nil end
    return u32(S.ufld.bits:get_data(u))
end

-- the selected grid cell's shop id (ui = the ui5132 instance of this canUnlock call), or nil
local function selected_shop(ui)
    local grid = ui:get_field(S.fld.board_gui)
    if grid == nil then return nil end
    local gi = S.md.sel_info:call(grid)
    if gi == nil then return nil end
    return u32(gi:get_field(S.fld.target))
end

-- ---------------------------------------------------------------------------
-- Reserve (pure apart from the unit reads)
-- ---------------------------------------------------------------------------
-- lower rank first; a cell before a bingo tier; then the shop id
local function better(a, b)
    if a.rank ~= b.rank then return a.rank < b.rank end
    if a.kind ~= b.kind then return a.kind == "cell" end
    return a.shop < b.shop
end

-- data + bought(id) -> { set = permitted cells, n = |R| (counted cells), first = the reserving entry of the lowest
-- reserved rank, coins }. A progression tier reserves each line cell by the cell's own rank.
function core.reserve_of(d, bought)
    local set, counted, n, first, frank = {}, {}, 0, nil, nil
    local c = d.coins
    local function add(id, e, rank, permit)
        if not counted[id] then counted[id] = true; n = n + 1 end
        if permit then set[id] = true end
        if first == nil or rank < frank or (rank == frank and better(e, first)) then first, frank = e, rank end
    end
    for _, e in ipairs(d.cells) do
        if e.rank <= c and e.progression ~= false and not bought(e.shop) then add(e.shop, e, e.rank, true) end
    end
    for _, e in ipairs(d.tiers) do
        if e.progression ~= false and not bought(e.shop) then  -- any tier rank: each cell by its own rank
            for i, cid in ipairs(e.cells) do
                if not bought(cid) then
                    local rk = e.cranks[i]
                    if rk == false then                               -- no cell_ranks value: the cell's own entry
                        local ce = d.by_id[cid]
                        if ce ~= nil and ce.kind == "cell" then rk = ce.rank end
                    end
                    if rk == false then rk = e.rank end  -- no own rank: the tier's rank
                    if rk <= c then add(cid, e, rk, true) end
                end
            end
        end
    end
    return { set = set, n = n, first = first, coins = c }
end

local function recompute(now)
    local d = S.data
    if d == nil then S.R = nil; return end
    local mgr = singleton(SM)
    if mgr == nil then S.R = nil; return end             -- no unit system (title / load): no refusal
    local bits, missing = {}, 0
    for _, id in ipairs(d.ids) do
        local ok, b = pcall(read_unit, mgr, id)
        if ok and b ~= nil then bits[id] = b else missing = missing + 1 end
    end
    local r = core.reserve_of(d, function(id)
        local b = bits[id]
        return b ~= nil and has_bit(b, BOUGHT_BIT)        -- unreadable = unbought = reserved (conservative)
    end)
    r.t, r.reads, r.missing = now, #d.ids, missing
    S.R = r
    S.counters.recomputes = S.counters.recomputes + 1
    S.counters.unit_missing = S.counters.unit_missing + missing
end

-- Returns allowed (bool), reason. Never refuses without data.
-- arrived = coins that came into the hand since the poll that read the file (>= 0).
function core.decide(shop, held, arrived)
    local r = S.R
    if r == nil or S.data == nil then return true, "no_data" end
    if shop == nil then return true, "sel_unknown" end
    if TIER[shop] then return true, "tier" end
    if not CELL[shop] then return true, "unknown_id" end
    if held == nil then return true, "coins_unknown" end
    if r.set[shop] then return true, "reserved_cell" end
    if held < 1 then return true, "coins_zero" end  -- the game said yes: never a false "reserved"
    local need = r.n + math.max(0, arrived or 0)
    if need == 0 then return true, "nothing_reserved" end
    if held - 1 >= need then return true, "surplus" end
    return false, "reserved"
end

-- coins that came into the hand since the last poll's coin read: H + cell purchases since - H then, >= 0
local function arrived_since(held)
    if held == nil or S.held_base == nil then return 0 end
    return math.max(0, held + S.spent - S.held_base)
end

function IC.poll_run(now)
    if not S.dirty and S.file_t ~= nil and now >= S.file_t and now - S.file_t < FILE_PERIOD then return end
    local dirty = S.dirty
    S.file_t, S.dirty = now, false
    S.counters.polls = S.counters.polls + 1
    local ok, err = pcall(core.load_file)
    if not ok then data_clear("load_error"); S.last_error = short("file", err) end
    local d = S.data
    local tag = d ~= nil and ("loaded:" .. d.n .. ":" .. d.coins .. ":" .. d.with_text) or tostring(S.file_error)
    if tag ~= S.file_tag then                            -- file state change -> one event
        S.file_tag = tag
        emit({ t = ms(now), kind = "file", reason = d ~= nil and "loaded" or S.file_error, n = d ~= nil and d.n or 0,
               coins = d ~= nil and d.coins or nil })
    end
    if reserve_active() and S.md.find ~= nil then
        local r = S.R
        local in_use = S.club_t ~= nil and now >= S.club_t and now - S.club_t <= CLUB_ACTIVE_S
        if r == nil or dirty or in_use or r.t == nil or now < r.t or now - r.t >= RECOMPUTE_IDLE then
            local rok, rerr = pcall(recompute, now)
            if not rok then S.R = nil; S.last_error = short("recompute", rerr) end
        end
        local cok, h = pcall(read_coins)
        S.held = cok and h or nil
        S.held_base, S.spent = S.held, 0  -- basis: the coins in hand at this file read
    end
end

-- ---------------------------------------------------------------------------
-- Notify (refusal)
-- ---------------------------------------------------------------------------
-- one message row in the AP console overlay (ap_notify_overlay "message" entry shape), when that module is loaded
local function push_overlay(text)
    local ov = package.loaded[OVERLAY_MOD]
    if type(ov) ~= "table" or type(ov.state) ~= "function" then return false end
    local st = ov.state()
    if type(st) ~= "table" or type(st.lines) ~= "table" then return false end
    local s = string.sub(text, 1, TOAST_MAX)
    st.lines[#st.lines + 1] = { seq = 0, classification = "trap", item = s, text = s, message = true, at = clock() }
    while #st.lines > OVERLAY_LINES do table.remove(st.lines, 1) end
    return true
end

local function notify(ui, text, now)
    if S.toast_t == nil or now < S.toast_t or now - S.toast_t >= TOAST_GAP then
        local ok, pushed = pcall(push_overlay, text)
        if ok and pushed then S.toast_t = now; S.counters.toasts = S.counters.toasts + 1 end
    end
    if S.display == "armed" and S.fld.info_gui ~= nil then   -- the panel body shows the reason until the next focus
        local ok = pcall(function()
            local info = ui:get_field(S.fld.info_gui)
            if info ~= nil then set_text(info, S.fld.body, text) end
        end)
        if not ok then S.counters.read_errors = S.counters.read_errors + 1 end
    end
end

-- ---------------------------------------------------------------------------
-- Hooks: canUnlock (veto), purchase (read-only leak detector)
-- ---------------------------------------------------------------------------
local function cu_body(ui, retval)
    local rv = low32(S.sdk.to_int64(retval))
    if rv == nil or rv % 256 == 0 then return nil end    -- the game already says no (or unreadable): unchanged
    local now = clock()
    S.counters.presses = S.counters.presses + 1
    local sok, shop = pcall(selected_shop, ui)
    if not sok then shop = nil; S.counters.read_errors = S.counters.read_errors + 1 end
    local cok, held = pcall(read_coins)
    if not cok then held = nil; S.counters.read_errors = S.counters.read_errors + 1 end
    local arrived = arrived_since(held)
    local allowed, why = core.decide(shop, held, arrived)
    if allowed then
        S.counters.allowed = S.counters.allowed + 1
        local k = "pass_" .. why
        if S.counters[k] ~= nil then S.counters[k] = S.counters[k] + 1 end
        return nil
    end
    local r = S.R
    local first = r.first
    local text = first ~= nil and first.reason or "1 coin reserved: a new Cabin Coin is being listed, try again"
    S.last_refusal = { __order = LAST_ORDER, t = ms(now), shop_id = shop, coins = held, reserve = r.n,
                       first = first ~= nil and first.shop or nil, text = text }
    emit({ t = ms(now), kind = "refuse", shop_id = shop, decision = "refused",
           reason = why, coins = held, reserve = r.n, first = first ~= nil and first.shop or nil, n = arrived,
           text = text })
    S.counters.refused = S.counters.refused + 1
    notify(ui, text, now)
    return S.false_ptr
end

local function cu_pre(args)
    if reserve_active() then
        local t0 = clock()
        local ok, err = pcall(function()
            touch_club()
            local st = storage()
            if st == nil then return end
            st.ssp_cu = nil  -- never a slot left by an earlier call
            if S.R ~= nil then st.ssp_cu = S.sdk.to_managed_object(args[2]) end
        end)
        if not ok then fault("reserve", "can_unlock_pre", err) end
        IC.tadd("can_unlock_pre", t0)
    end
    return S.co
end

local function cu_post(retval)
    if not reserve_active() then return retval end
    local t0 = clock()
    local st = storage()
    local ui = st ~= nil and st.ssp_cu or nil
    if ui == nil then return retval end
    st.ssp_cu = nil
    local ok, v = pcall(cu_body, ui, retval)
    IC.tadd("can_unlock_post", t0)
    if not ok then fault("reserve", "can_unlock_post", v); return retval end
    if v ~= nil then return v end
    return retval
end

local function pu_body(args)
    local shop = low32(S.sdk.to_int64(args[3]))
    if shop == nil or not CELL[shop] then return end
    S.dirty = true                                       -- the next poll recomputes the reserve at once
    S.counters.purchases = S.counters.purchases + 1
    local cok, held = pcall(read_coins)
    if not cok then held = nil end
    -- decided with the coins held before this purchase
    local allowed, why = core.decide(shop, held, arrived_since(held))
    S.spent = S.spent + 1  -- this purchase's coin leaves the hand
    local decision = allowed and "allowed" or "leak"
    if decision == "leak" then S.counters.leaks = S.counters.leaks + 1 end
    emit({ kind = "purchase", shop_id = shop, decision = decision, reason = why, coins = held,
           reserve = S.R ~= nil and S.R.n or nil })
end

local function pu_pre(args)
    if reserve_active() then pcall(touch_club) end
    if S.data ~= nil and reserve_active() then
        local ok, err = pcall(pu_body, args)
        if not ok then S.counters.hook_errors =
            S.counters.hook_errors + 1; S.last_error = short("purchase_pre", err) end
    end
    return S.co
end

local function pu_post(retval) return retval end

-- ---------------------------------------------------------------------------
-- Hooks: InGameShopItemInformationGui.setup(UInt32 shopId, Boolean bought) (display)
-- ---------------------------------------------------------------------------
local function ds_body_pre(args)
    local shop = low32(S.sdk.to_int64(args[3]))
    local e = shop ~= nil and S.data.by_id[shop] or nil
    if e == nil or e.header == nil then return end
    local st = storage()
    if st == nil then return end
    local info = S.sdk.to_managed_object(args[2])
    if info == nil then return end
    st.ssp_ds = { info = info, e = e }
end

local function note_display(e, kind)
    S.last_display = { __order = DISP_ORDER, t = ms(clock()), shop_id = e.shop, header = e.header, body = e.body }
    if not S.shown[e.shop] and S.shown_n < SHOWN_EVENTS then   -- one event per shop id, the first few per boot
        S.shown[e.shop], S.shown_n = true, S.shown_n + 1
        emit({ kind = "display", shop_id = e.shop, decision = kind, text = e.header })
    end
end

local function ds_body_post(x)
    local e = x.e
    local okh = set_text(x.info, S.fld.header, e.header)
    local okb = (e.body == nil) or set_text(x.info, S.fld.body, e.body)
    if okh and okb then
        S.counters.displayed = S.counters.displayed + 1
        note_display(e, "displayed")
    else
        S.counters.display_failed = S.counters.display_failed + 1
        emit({ kind = "display", shop_id = e.shop, decision = "failed", reason = okh and "body" or "header" })
    end
end

local function ds_pre(args)
    local t0 = clock()                                   -- perf: display_pre = this whole hook, thumb_pre = its part
    if display_active() then
        local ok, err = pcall(function()
            touch_club()
            local st = storage()
            if st ~= nil then st.ssp_ds = nil end  -- never a slot left by an earlier call
            if S.data ~= nil then ds_body_pre(args) end
        end)
        if not ok then fault("display", "display_pre", err) end
    end
    if THUMB.on() then  -- the detail picture: its own pcall, its own
        local t1 = clock()
        local ok, err = pcall(THUMB.pre, args)           -- latch (never the text display's)
        if not ok then THUMB.off("error", short("thumb_pre", err)) end
        IC.tadd("thumb_pre", t1)
    end
    IC.tadd("display_pre", t0)
    return S.co
end

local function ds_post(retval)
    local t0 = clock()
    local TH = S.icon.thumb  -- the want never outlives its setup call
    if TH.want_info ~= nil then TH.want_info, TH.want_shop = nil, nil; TH.c.expired = TH.c.expired + 1 end
    if display_active() then
        local st = storage()
        local x = st ~= nil and st.ssp_ds or nil
        if x ~= nil then
            st.ssp_ds = nil
            local ok, err = pcall(ds_body_post, x)
            if not ok then fault("display", "display_post", err) end
        end
    end
    IC.tadd("display_post", t0)
    return retval
end

local function install_reserve(sdk_)
    if type(sdk_.to_ptr) ~= "function" then fail("to_ptr_unavailable") end
    local pok, fp = pcall(sdk_.to_ptr, false)
    if not pok or fp == nil then fail("to_ptr_unavailable") end
    local ufld = verify_unit_fields(sdk_)
    local md = {}
    for _, k in ipairs({ "can_unlock", "sel_info", "qty", "find" }) do md[k] = verify_method(sdk_, SPECS[k]) end
    local fb, ft = verify_field(sdk_, "board_gui"), verify_field(sdk_, "target")
    local iok, fi = pcall(verify_field, sdk_, "info_gui")    -- optional: only the panel reason text needs it
    local pmd = nil
    local vok, m = pcall(verify_method, sdk_, SPECS.purchase)   -- optional: the read-only leak detector
    if vok then pmd = m end
    S.false_ptr, S.ufld = fp, ufld
    S.md.can_unlock, S.md.sel_info, S.md.qty, S.md.find = md.can_unlock, md.sel_info, md.qty, md.find
    S.fld.board_gui, S.fld.target = fb, ft
    if iok then S.fld.info_gui = fi end
    if not pcall(sdk_.hook, md.can_unlock, cu_pre, cu_post) then
        S.md.find = nil                                   -- no recompute without the veto
        fail("hook_failed_can_unlock")
    end
    if pmd == nil then S.leak_hook = "unverified"
    elseif pcall(sdk_.hook, pmd, pu_pre, pu_post) then S.leak_hook = "armed"
    else S.leak_hook = "hook_failed" end
end

local function install_display(sdk_)
    if type(sdk_.create_managed_string) ~= "function" then fail("create_managed_string_unavailable") end
    local setup = verify_method(sdk_, SPECS.info_setup)
    local set_str = verify_method(sdk_, SPECS.set_str)
    local fh, fbo = verify_field(sdk_, "header"), verify_field(sdk_, "body")
    S.md.set_str, S.fld.header, S.fld.body = set_str, fh, fbo
    if not pcall(sdk_.hook, setup, ds_pre, ds_post) then fail("hook_failed_info_setup") end
end

core.ds_pre, core.ds_post = ds_pre, ds_post
core.install_reserve, core.install_display = install_reserve, install_display
