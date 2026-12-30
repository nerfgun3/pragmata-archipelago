--
-- pragmata_ap.stamp_shop_file -- reads pragmata_ap/stamp_shop.json written by the runner: item texts,
-- entry parsing and the guarded file load. Runs from the poll, never inside a hook.
--

local core = require("pragmata_ap.stamp_shop_core")
local FILE_PATH, FILE_SCHEMA, FILE_MAX_READ, FILE_MAX_AGE, ENTRY_CAP, LIST_CAP =
    core.FILE_PATH, core.FILE_SCHEMA, core.FILE_MAX_READ, core.FILE_MAX_AGE, core.ENTRY_CAP, core.LIST_CAP
local COIN_ID, RANK_MAX, COINS_MAX, ITEM_MAX, PLAYER_MAX, ITEM_RAW_MAX =
    core.COIN_ID, core.RANK_MAX, core.COINS_MAX, core.ITEM_MAX, core.PLAYER_MAX, core.ITEM_RAW_MAX
local CLASS_COLOR, SEP, NO_ITEM, NO_INFO, CELL, TIER =
    core.CLASS_COLOR, core.SEP, core.NO_ITEM, core.NO_INFO, core.CELL, core.TIER
local S, nint, u32, clean, class_of, data_clear =
    core.S, core.nint, core.u32, core.clean, core.class_of, core.data_clear

local function who_of(e)
    if e.own == true then return "you" end
    return clean(e.player, PLAYER_MAX)
end

-- Clean item name of at most ITEM_MAX chars, or nil: a longer name first drops a trailing "(...)" group
-- ("Ability: Offense Mode (hacking mode)" -> "Ability: Offense Mode"), then is cut.
local function item_name(e)
    local s = clean(e.item, ITEM_RAW_MAX)
    if s == nil or #s <= ITEM_MAX then return s end
    local base = (string.gsub(s, "%s*%b()$", ""))
    if base ~= "" then s = base end
    if #s > ITEM_MAX then s = (string.gsub(string.sub(s, 1, ITEM_MAX), "%s+$", "")) end
    return s
end

-- s wrapped in the class color tag (the game's inline <COLOR rrggbb>..</COLOR>); unknown class = s unchanged.
local function tint(s, cls)
    local c = cls ~= nil and CLASS_COLOR[cls] or nil
    if c == nil then return s end
    return "<COLOR " .. c .. ">" .. s .. "</COLOR>"
end

-- Returns header, body (nil, nil = keep the vanilla texts). cfg = { header, body } (booleans): color the
-- item name / the class word (nil cfg = plain text). Names are clean() (no "<" ">"): the only tags are ours.
function core.texts(e, cfg)
    local item, who = item_name(e), who_of(e)
    if item == nil and who == nil then return nil, nil end
    cfg = type(cfg) == "table" and cfg or {}
    local cls = class_of(e.flags)
    local header = item or NO_ITEM
    if cfg.header == true then header = tint(header, cls) end
    local word = cls
    if word ~= nil and cfg.body == true then word = tint(word, cls) end
    local body
    if who ~= nil and word ~= nil then body = "for " .. who .. SEP .. word
    elseif who ~= nil then body = "for " .. who
    else body = word or NO_INFO end  -- never a vanilla description under an AP name
    return header, body
end

-- Refusal reason naming a reserving entry: "1 coin reserved for: <item> (<player>), Board b cell c" or
-- "..., Board b Bingo tier t+1".
function core.reason_text(e)
    local s = "1 coin reserved for: " .. (item_name(e) or "item")
    local who = who_of(e)
    if who ~= nil then s = s .. " (" .. who .. ")" end
    if e.board ~= nil then
        s = s .. string.format(", Board %d", e.board)
        if e.kind == "bingo" then
            s = s .. (e.tier ~= nil and string.format(" Bingo tier %d", e.tier + 1) or " Bingo")
        elseif e.cell ~= nil then
            s = s .. string.format(" cell %d", e.cell)
        end
    end
    return s
end

-- ---------------------------------------------------------------------------
-- File (core.poll from the entry's frame poll; never inside a hook)
-- ---------------------------------------------------------------------------
local function parse_entry(r)
    if type(r) ~= "table" then return nil end
    local id, kind = u32(r.shop_id), r.kind
    if id == nil or id == 0 then return nil end
    if kind == "cell" then
        if not CELL[id] then return nil end
    elseif kind == "bingo" then
        if not TIER[id] then return nil end
    else
        return nil
    end
    local rank = nint(r.rank, 0, RANK_MAX)
    if rank == nil then return nil end
    local e = { shop = id, kind = kind, rank = rank, board = nint(r.board, 0, 64), cell = nint(r.cell, 0, 255),
                tier = nint(r.tier, 0, 64), flags = nint(r.flags, 0, 255) }
    if type(r.item) == "string" then e.item = r.item end
    if type(r.player) == "string" then e.player = r.player end
    if type(r.own) == "boolean" then e.own = r.own end
    if type(r.progression) == "boolean" then e.progression = r.progression end  -- nil = unknown = progression
    if kind == "bingo" then
        local cl, cr = r.cells, r.cell_ranks  -- cell_ranks: parallel to cells, each cell's own rank
        if type(cl) ~= "table" then return nil end
        if type(cr) ~= "table" then cr = nil end
        e.cells, e.cranks = {}, {}
        local seen = {}
        for i = 1, math.min(#cl, LIST_CAP) do
            local cid = u32(cl[i])
            if cid ~= nil and CELL[cid] and not seen[cid] then
                seen[cid] = true
                e.cells[#e.cells + 1] = cid
                e.cranks[#e.cells] = (cr ~= nil and nint(cr[i], 0, RANK_MAX)) or false   -- false = rank unknown
            end
        end
    end
    e.header, e.body = core.texts(e, S.color)
    e.reason = core.reason_text(e)
    return e
end

-- doc (decoded JSON table) -> data, or nil + error string.
function core.parse(doc)
    if type(doc) ~= "table" then return nil, "not_an_object" end
    if doc.schema ~= FILE_SCHEMA then return nil, "wrong_schema" end
    if u32(doc.coin_item_id) ~= COIN_ID then return nil, "bad_coin_item_id" end
    local c = nint(doc.coins_found, 0, COINS_MAX)
    if c == nil then return nil, "bad_coins_found" end
    local list = doc.entries
    if type(list) ~= "table" then return nil, "bad_entries" end
    local d = { coins = c, cells = {}, tiers = {}, by_id = {}, ids = {}, n = 0, refused = 0, with_text = 0,
                slot = clean(doc.slot, 40), seed = clean(doc.seed, 40), scout_complete = doc.scout_complete == true }
    local want = {}
    local function need(id)
        if not want[id] then want[id] = true; d.ids[#d.ids + 1] = id end
    end
    local total = #list
    for i = 1, math.min(total, ENTRY_CAP) do
        local e = parse_entry(list[i])
        if e == nil or d.by_id[e.shop] ~= nil then
            d.refused = d.refused + 1
        else
            d.by_id[e.shop], d.n = e, d.n + 1
            if e.header ~= nil then d.with_text = d.with_text + 1 end
            if e.kind == "cell" then d.cells[#d.cells + 1] = e else d.tiers[#d.tiers + 1] = e end
            need(e.shop)
            for _, cid in ipairs(e.cells or {}) do need(cid) end
        end
    end
    if total > ENTRY_CAP then d.refused = d.refused + (total - ENTRY_CAP) end
    if d.n == 0 then return nil, "no_entries" end
    return d
end

local function load_file()
    local open = S.env.open or io.open
    local ok, f = pcall(open, FILE_PATH, "r")
    if not ok or f == nil then S.file_text = nil; data_clear("missing"); return end
    local rok, text = pcall(function() local t = f:read(FILE_MAX_READ + 1); f:close(); return t end)
    if not rok or type(text) ~= "string" then S.file_text = nil; data_clear("unreadable"); return end
    if #text > FILE_MAX_READ then S.file_text = nil; data_clear("too_large"); return end
    if text ~= S.file_text then  -- changed: re-parse (else reuse the parse, re-check the age)
        S.file_text = text
        S.file_parsed, S.file_parse_err, S.file_written = nil, nil, nil
        local loader = S.env.json_load
        if loader == nil and type(json) == "table" then loader = json.load_file end
        if type(loader) ~= "function" then S.file_parse_err = "json_unavailable"
        else
            local jok, doc = pcall(loader, FILE_PATH)
            if not jok then S.file_parse_err = "invalid_json"
            else
                S.file_parsed, S.file_parse_err = core.parse(doc)
                if type(doc) == "table" then S.file_written = doc.written_at end
                S.counters.file_loads = S.counters.file_loads + 1
            end
        end
    end
    if S.file_parsed == nil then data_clear(S.file_parse_err or "invalid_json"); return end
    local tf = S.env.time or os.time
    local tok, nowt = pcall(tf)
    local wa = S.file_written
    if type(wa) ~= "number" or wa ~= wa then data_clear("written_at_missing"); return end
    if not tok or type(nowt) ~= "number" or nowt - wa > FILE_MAX_AGE then data_clear("written_at_stale"); return end
    if S.data ~= S.file_parsed then S.R = nil end  -- new content: the reserve is recomputed below
    S.data, S.file_error = S.file_parsed, nil
end

core.load_file = load_file
