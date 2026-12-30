-- ap_notify_overlay.lua: optional, off-by-default receive feed. Reads the notify files written by the runner
-- (bridge/ap_notify.py, schema pragmata.ap_notify/1) and shows one row per item as a borderless text feed,
-- fixed top-left: "Received <item> from <sender> (<location>)" or "Found your <item> (<location>)" (own slot).
-- Colours follow Archipelago: item = classification colour, sender = player colour, location = green.
-- No backdrop: every glyph run gets a 1 px dark outline. The newest row is drawn at full alpha for
-- HOLD_SECONDS; older rows are dimmed to DIM_ALPHA; rows expire after the row lifetime. Expanded (REFramework
-- UI > AP console) shows up to FEED_MAX_EXPANDED rows, else the newest only.
-- No game method calls, no game state written, no directory listing: it only io.open()s
-- <data>/pragmata_ap/notify/latest.json (once, on the first poll) and <seq+1>.json (paths are relative to
-- reframework/data/), all under pcall. latest.json sets the start cursor, so older entries are not replayed
-- after a game restart. Missing optional fields (sender_is_self / location / sender) degrade to
-- "Received <item>[ from <sender>]".

local M = {}

local DIR = "pragmata_ap/notify/"
local LATEST = DIR .. "latest.json"
local LATEST_SCHEMA = "pragmata.ap_notify_latest/1"
local POLL_PERIOD = 0.25      -- <= 4 Hz
local HOLD_SECONDS = 7.0      -- newest row at full alpha this long
-- Row lifetime (prefs.row_seconds; 'Row lifetime' slider): rows older than this disappear. The
-- default is long enough for 'expanded' to show a history, as items can arrive a minute apart.
local ROW_SECONDS, ROW_MIN, ROW_MAX = 120, 10, 600
local DIM_ALPHA = 0.55
local LINES_MAX = 8           -- stored rows (only FEED_MAX_EXPANDED are drawn)
local FEED_MAX_EXPANDED = 5
local FEED_X, FEED_Y, LINE_H = 24, 24, 24   -- fixed top-left; LINE_H only used by the draw.text fallback
local MAX_READ = 2048
local MAX_TEXT = 80

-- Official AP text colours (RGB). Segment colours are converted to ARGB (draw.text) / ABGR (imgui).
local RGB = {
    progression = 0xAF99EF, useful = 0x6D8BE8, trap = 0xFA8072, filler = 0x00EEEE,
    self = 0xEE00EE, other = 0xFAFAD2, location = 0x00FF7F, plain = 0xFFFFFF,
}
local function argb(rgb) return 0xFF000000 + rgb end
local function abgr(rgb)
    local r, g, b = math.floor(rgb / 0x10000) % 256, math.floor(rgb / 0x100) % 256, rgb % 256
    return 0xFF000000 + b * 0x10000 + g * 0x100 + r
end
local SHADOW_ARGB = 0xFF000000     -- 1 px text outline (black: same value in ARGB and ABGR)
local OUTLINE = { { 1, 1 }, { -1, 1 }, { 1, -1 }, { -1, -1 } }
local PREFS_PATH = "pragmata_ap/notify_prefs.json"   -- {"expanded":true|false,"font_size":N,"row_seconds":N}
-- Feed text size (imgui path), in px. The default UI font is 16 px, which is too small here.
local FONT_SIZE, FONT_MIN, FONT_MAX = 26, 12, 48
local prefs, prefs_loaded = { expanded = true, font_size = FONT_SIZE, row_seconds = ROW_SECONDS }, false
local function clamp_int(v, lo, hi, default)
    if type(v) ~= "number" or v ~= v then return default end
    return math.max(lo, math.min(hi, math.floor(v)))
end
local function row_seconds() return clamp_int(prefs.row_seconds, ROW_MIN, ROW_MAX, ROW_SECONDS) end
M.row_seconds = row_seconds
local CHAR_W = 7                   -- approx. px per character of the default draw.text font (fallback path only)

local env = { open = nil, clock = nil }
local function fresh() return { last_seq = 0, latest_read = false, lines = {}, last_poll = -1e9, errors = 0 } end
local st = fresh()

function M.configure(e) env.open = e.open or env.open; env.clock = e.clock or env.clock end
function M.reset() st = fresh() end
function M.set_cursor(n)
    if type(n) == "number" and n >= 0 then st.last_seq = math.floor(n); st.latest_read = true end
end
function M.state() return st end

local function now()
    if env.clock then return env.clock() end
    if os.clock then return os.clock() end
    return 0
end

local function clean(s)
    s = tostring(s or ""):gsub("[^\32-\126]", "?")
    return s:sub(1, MAX_TEXT)
end

-- Parse a flat JSON object of string/number values. Returns table or nil.
function M.parse(text)
    if type(text) ~= "string" or #text > MAX_READ then return nil end
    local out, pos = {}, text:match("^%s*{()")
    if not pos then return nil end
    while true do
        local k, p = text:match('^%s*"([%w_]+)"%s*:%s*()', pos)
        if not k then break end
        local v, np
        if text:sub(p, p) == '"' then
            local buf, i = {}, p + 1
            while true do
                local c = text:sub(i, i)
                if c == "" then return nil end
                if c == '"' then break end
                if c == "\\" then
                    local e = text:sub(i + 1, i + 1)
                    if e == "u" then
                        local hex = text:sub(i + 2, i + 5)
                        if not hex:match("^%x%x%x%x$") then return nil end
                        local cp = tonumber(hex, 16)
                        buf[#buf + 1] = (cp >= 32 and cp < 127) and string.char(cp) or "?"
                        i = i + 6
                    else
                        local map = { n = " ", t = " ", r = " ", b = " ", f = " " }
                        buf[#buf + 1] = map[e] or e
                        i = i + 2
                    end
                else
                    buf[#buf + 1] = c
                    i = i + 1
                end
            end
            v, np = table.concat(buf), i + 1
        else
            local num, e = text:match("^(-?%d+%.?%d*)()", p)
            if num then v, np = tonumber(num), e
            else
                local lit, e2 = text:match("^(%a+)()", p)
                if not lit then return nil end
                if lit == "true" then v = true elseif lit == "false" then v = false else v = nil end
                np = e2
            end
        end
        out[k] = v
        local nxt = text:match("^%s*,()", np)
        if not nxt then pos = np; break end
        pos = nxt
    end
    if not text:match("^%s*}", pos) then return nil end
    return out
end

local function validate(doc, seq)
    if type(doc) ~= "table" or doc.schema ~= "pragmata.ap_notify/1" then return nil end
    if doc.seq ~= seq or type(doc.item) ~= "string" then return nil end
    local cls = doc.classification
    if not RGB[cls] or cls == "self" or cls == "other" or cls == "location" or cls == "plain" then cls = "filler" end
    local e = { seq = seq, classification = cls, item = clean(doc.item) }
    if doc.kind == "message" then
        e.message = true
        e.text = e.item
        return e
    end
    e.sender = clean(doc.sender)
    if e.sender == "" then e.sender = nil end
    if type(doc.sender_is_self) == "boolean" then e.self = doc.sender_is_self end
    local loc = clean(doc.location)
    if loc ~= "" then e.location = loc end
    -- plain text form (API / tests): same words the coloured segments spell out
    local text
    if e.self then text = "Found your " .. e.item
    else
        text = "Received " .. e.item
        if e.sender then text = text .. " from " .. e.sender end
    end
    if e.location then text = text .. " (" .. e.location .. ")" end
    e.text = text
    return e
end

-- Coloured segments of one row: { { text, rgb }, ... }
function M.segments(e)
    local c = RGB[e.classification] or RGB.filler
    if e.message then return { { e.item or e.text, c } } end
    local segs = {}
    if e.self then
        segs[#segs + 1] = { "Found your ", RGB.plain }
        segs[#segs + 1] = { e.item, c }
    else
        segs[#segs + 1] = { "Received ", RGB.plain }
        segs[#segs + 1] = { e.item, c }
        if e.sender then
            segs[#segs + 1] = { " from ", RGB.plain }
            segs[#segs + 1] = { e.sender, RGB.other }
        end
    end
    if e.location then
        segs[#segs + 1] = { " (", RGB.plain }
        segs[#segs + 1] = { e.location, RGB.location }
        segs[#segs + 1] = { ")", RGB.plain }
    end
    return segs
end

local function read_file(path)
    local open = env.open or io.open
    local ok, f = pcall(open, path, "r")
    if not ok or not f then return nil end
    local ok2, data = pcall(function() local d = f:read(MAX_READ + 1); f:close(); return d end)
    if not ok2 then return nil end
    return data
end

-- First poll only: cursor = latest.json seq (never replay older files). Missing / invalid: cursor unchanged.
local function read_latest()
    st.latest_read = true
    local data = read_file(LATEST)
    if not data then return end
    local ok, doc = pcall(M.parse, data)
    local seq = ok and type(doc) == "table" and doc.schema == LATEST_SCHEMA and doc.seq or nil
    if type(seq) == "number" and seq >= 0 and seq == math.floor(seq) and seq > st.last_seq then st.last_seq = seq end
end

-- Poll for seq+1 (at most once per POLL_PERIOD). Returns true when an entry was added to the console.
function M.poll(t)
    t = t or now()
    if t - st.last_poll < POLL_PERIOD then return false end
    st.last_poll = t
    if not st.latest_read then read_latest() end
    local seq = st.last_seq + 1
    local data = read_file(string.format("%s%08d.json", DIR, seq))
    if not data then return false end
    local ok, doc = pcall(M.parse, data)
    local toast = ok and validate(doc, seq) or nil
    if not toast then
        st.errors = st.errors + 1
        return false   -- malformed/partial: retry next poll (writer is atomic, so this is rare)
    end
    st.last_seq = seq
    toast.at = t
    st.lines[#st.lines + 1] = toast
    while #st.lines > LINES_MAX do table.remove(st.lines, 1) end
    return true
end

-- Newest console entry (or nil). No expiry; kept for API compatibility with the toast version.
function M.update(t)
    return st.lines[#st.lines]
end

-- Fade helper: scale the alpha byte of an ARGB/ABGR colour by f (0..1). nil when fully transparent.
local function with_alpha(c, f)
    if f >= 1 then return c end
    if f <= 0 then return nil end
    local a = math.floor((math.floor(c / 0x1000000) % 256) * f + 0.5)
    return c % 0x1000000 + a * 0x1000000
end

-- The icon hook: a simplified vector of the Archipelago logo (six coloured discs in a hex ring; see
-- THIRD_PARTY_NOTICES.md for the source and licence), each disc on a 1 px larger dark disc for contrast:
-- 12 filled_circle calls scaled to `size` px. An absent or failing draw.filled_circle returns false and the
-- row is text-only.
local ICON_DISCS = { -- { cx, cy (of 512), ARGB }
    { 255, 101, 0xFFC97682 }, { 400, 183, 0xFF75C275 }, { 405, 325, 0xFFCA94C2 },
    { 255, 410, 0xFFD9A07D }, { 107, 325, 0xFF767EBD }, { 110, 183, 0xFFEEE391 },
}
local ICON_BASE = 26
local ICON_R = 92 -- disc radius of 512 (source ~99, trimmed so neighbours do not smear)
function M.draw_icon(x, y, size, alpha)
    if not (draw and draw.filled_circle) then return false end
    size = size or ICON_BASE
    local k = size / 512
    local ok = pcall(function()
        local back = with_alpha(SHADOW_ARGB, alpha or 1)
        if back then
            for _, d in ipairs(ICON_DISCS) do
                draw.filled_circle(x + d[1] * k, y + d[2] * k, ICON_R * k + 1, back, 14)
            end
        end
        for _, d in ipairs(ICON_DISCS) do
            local c = with_alpha(d[3], alpha or 1)
            if c then draw.filled_circle(x + d[1] * k, y + d[2] * k, ICON_R * k, c, 14) end
        end
    end)
    return ok
end

-- Rows to draw, oldest first: alive (age <= row lifetime); expanded = last FEED_MAX_EXPANDED, collapsed = newest only.
-- Each: { e, f } with f = alpha factor (1 = newest within HOLD_SECONDS, DIM_ALPHA otherwise).
local function visible_rows(t)
    local alive, life = {}, row_seconds()
    for _, e in ipairs(st.lines) do
        if t - (e.at or t) <= life then alive[#alive + 1] = e end
    end
    local out = {}
    local first = prefs.expanded and math.max(1, #alive - FEED_MAX_EXPANDED + 1) or #alive
    for i = first, #alive do
        local e = alive[i]
        local newest = (e == alive[#alive])
        out[#out + 1] = { e = e, f = (newest and t - (e.at or t) <= HOLD_SECONDS) and 1 or DIM_ALPHA }
    end
    return out
end
M.visible_rows = visible_rows

local function xy(p)
    if type(p) ~= "table" and type(p) ~= "userdata" then return nil end
    local ok, x, y = pcall(function() return p.x or p[1], p.y or p[2] end)
    if ok and type(x) == "number" and type(y) == "number" then return x, y end
end

-- Fallback (no imgui window API): draw.text rows at fixed positions, 1 px outline, icon per row.
local function draw_rows_text(rows)
    local icon_h = LINE_H - 4
    for k, v in ipairs(rows) do
        local y = FEED_Y + (k - 1) * LINE_H
        local tx = FEED_X
        if M.draw_icon(FEED_X, y, icon_h, v.f) then tx = FEED_X + icon_h + 6 end
        for _, sg in ipairs(M.segments(v.e)) do
            local oc = with_alpha(SHADOW_ARGB, v.f)
            if oc then
                for _, d in ipairs(OUTLINE) do pcall(draw.text, sg[1], tx + d[1], y + 4 + d[2], oc) end
            end
            local col = with_alpha(argb(sg[2]), v.f)
            if col then pcall(draw.text, sg[1], tx, y + 4, col) end
            tx = tx + #sg[1] * CHAR_W
        end
    end
end

-- Preferred: one borderless imgui window; segments joined with same_line.
-- flags: NoTitleBar|NoResize|NoMove|NoScrollbar|NoCollapse|AlwaysAutoResize|NoBackground|NoSavedSettings|
--        NoMouseInputs|NoFocusOnAppearing|NoNavInputs|NoNavFocus
local FEED_FLAGS = 1 + 2 + 4 + 8 + 32 + 64 + 128 + 256 + 512 + 4096 + 65536 + 131072
-- Larger feed font (the default UI font is 16 px). The pinned REFramework build has dynamic fonts:
-- imgui.push_font_size(size) / pop_font_size(). Fallback for builds without it: load_font(nil, size) (the
-- default font as an int handle) + push_font(handle, size).
local font, font_size_loaded = nil, nil
local function feed_font_size() return clamp_int(prefs.font_size, FONT_MIN, FONT_MAX, FONT_SIZE) end
M.feed_font_size = feed_font_size
function M.load_font(size)
    size = size or feed_font_size()
    if font ~= nil and font_size_loaded == size then return font end
    if not (imgui and imgui.load_font) then return font end
    local ok, h = pcall(imgui.load_font, nil, size)
    if ok and type(h) == "number" then font, font_size_loaded = h, size end
    return font
end
function M.font() return font end
function M.reset_font() font, font_size_loaded = nil, nil end

-- Push the feed size; returns the matching pop function or nil (nothing pushed).
local function push_feed_font()
    local size = feed_font_size()
    if imgui.push_font_size and imgui.pop_font_size then
        if pcall(imgui.push_font_size, size) then return imgui.pop_font_size end
        return nil
    end
    if imgui.push_font and imgui.pop_font then
        local h = M.load_font(size)
        if h ~= nil and pcall(imgui.push_font, h, size) then return imgui.pop_font end
    end
    return nil
end

local function draw_rows_imgui(rows)
    local pop = push_feed_font()
    local ok, err = pcall(function()
        M._draw_window(rows)
    end)
    if pop then pcall(pop) end
    if not ok then error(err, 0) end
end

-- One text run with a 1 px dark outline drawn by imgui itself: 4 shadow copies at +-1 px via
-- set_cursor_screen_pos, then the coloured run at the original position, so the cursor / same_line continue
-- from the coloured item. (draw.text uses another font and position, which misaligns the shadow.)
-- text_colored passes the text as ImGui's printf format, so '%' is escaped. Returns the screen position right
-- after the run (origin + calc_text_size of the raw text) or nil when unknown.
local function outlined_text(s, col, oc)
    local fmt = s:gsub("%%", "%%%%")
    local sx, sy
    if imgui.get_cursor_screen_pos then sx, sy = xy(imgui.get_cursor_screen_pos()) end
    if sx and oc and imgui.set_cursor_screen_pos then
        for _, d in ipairs(OUTLINE) do
            imgui.set_cursor_screen_pos({ sx + d[1], sy + d[2] })
            imgui.text_colored(fmt, oc)
        end
        imgui.set_cursor_screen_pos({ sx, sy })
    end
    imgui.text_colored(fmt, col)
    if sx and imgui.calc_text_size then
        local ok, w = pcall(function() local sz = imgui.calc_text_size(s); return sz.x or sz[1] end)
        if ok and type(w) == "number" then return sx + w, sy end
    end
    return nil
end

function M._draw_window(rows)
    if imgui.set_next_window_pos then pcall(imgui.set_next_window_pos, { FEED_X, FEED_Y }, 1) end
    local open = imgui.begin_window("##pragmata_ap_feed", true, FEED_FLAGS)
    -- the row body runs under pcall so end_window always follows a begin_window
    local ok, err = pcall(function()
    if open then
        local lh = 18
        if imgui.calc_text_size then
            pcall(function() local sz = imgui.calc_text_size("A"); lh = sz.y or sz[2] or lh end)
        end
        local can_pos = imgui.get_cursor_screen_pos and imgui.set_cursor_screen_pos
        for _, v in ipairs(rows) do
            -- icon: drawn at the row start (background draw list, behind this NoBackground
            -- window), then the cursor is moved past it (this build has no imgui.dummy).
            if can_pos then
                local px, py = xy(imgui.get_cursor_screen_pos())
                if px and M.draw_icon(px, py, lh, v.f) then imgui.set_cursor_screen_pos({ px + lh + 6, py }) end
            end
            local oc = with_alpha(SHADOW_ARGB, v.f)
            local nx, ny   -- end of the previous coloured run
            for i, sg in ipairs(M.segments(v.e)) do
                -- this build's same_line() takes no arguments (default ItemSpacing gap): keep the
                -- line with same_line, then butt the segment against the previous run (the
                -- segments carry their own spaces).
                if i > 1 then
                    imgui.same_line()
                    if nx and imgui.set_cursor_screen_pos then imgui.set_cursor_screen_pos({ nx, ny }) end
                end
                local col = with_alpha(abgr(sg[2]), v.f)
                if col then nx, ny = outlined_text(sg[1], col, oc) end
            end
        end
    end
    end)
    imgui.end_window()
    if not ok then error(err, 0) end
end

local function draw_console(t)
    local rows = visible_rows(t)
    if #rows == 0 then return end
    if imgui and imgui.begin_window and imgui.text_colored and imgui.same_line then
        draw_rows_imgui(rows)
    elseif draw and draw.text then
        draw_rows_text(rows)
    end
end

-- User option (collapsed / expanded) persisted as tiny JSON under reframework/data/. Fails safe to defaults.
function M.prefs() return prefs end
function M.reset_prefs()
    prefs.expanded = true; prefs.font_size = FONT_SIZE; prefs.row_seconds = ROW_SECONDS; prefs_loaded = false
end
function M.load_prefs()
    prefs_loaded = true
    local data = read_file(PREFS_PATH)
    if not data then return end
    local ok, doc = pcall(M.parse, data)
    if not (ok and type(doc) == "table") then return end
    if type(doc.expanded) == "boolean" then prefs.expanded = doc.expanded end
    if type(doc.font_size) == "number" then prefs.font_size = doc.font_size; prefs.font_size = feed_font_size() end
    if type(doc.row_seconds) == "number" then prefs.row_seconds = doc.row_seconds; prefs.row_seconds = row_seconds() end
end
local function save_prefs()
    pcall(function()
        local f = (env.open or io.open)(PREFS_PATH, "w")
        if f then
            f:write('{"expanded":' .. tostring(prefs.expanded) .. ',"font_size":' .. tostring(feed_font_size())
                    .. ',"row_seconds":' .. tostring(row_seconds()) .. '}')
            f:close()
        end
    end)
end
function M.set_expanded(v)
    v = v and true or false
    if prefs.expanded == v then return end
    prefs.expanded = v
    save_prefs()
end
function M.set_font_size(v)
    if type(v) ~= "number" or v ~= v then return end
    v = clamp_int(v, FONT_MIN, FONT_MAX, FONT_SIZE)
    if prefs.font_size == v then return end
    prefs.font_size = v
    save_prefs()
end
function M.set_row_seconds(v)
    if type(v) ~= "number" or v ~= v then return end
    v = clamp_int(v, ROW_MIN, ROW_MAX, ROW_SECONDS)
    if prefs.row_seconds == v then return end
    prefs.row_seconds = v
    save_prefs()
end

-- Panel in the REFramework UI: checkbox + text-size slider under its own tree node. Drawing/UI only.
function M.draw_ui()
    if not (imgui and imgui.tree_node) then return end
    if not prefs_loaded then M.load_prefs() end
    if imgui.tree_node("AP console") then
        if imgui.checkbox then
            local changed, val = imgui.checkbox("Expanded (up to 5 rows; off = newest row only)", prefs.expanded)
            if changed then M.set_expanded(val) end
        end
        if imgui.slider_int then
            local changed, val = imgui.slider_int("Feed text size", feed_font_size(), FONT_MIN, FONT_MAX)
            if changed then M.set_font_size(val) end
            local rchanged, rval = imgui.slider_int("Row lifetime (s)", row_seconds(), ROW_MIN, ROW_MAX)
            if rchanged then M.set_row_seconds(rval) end
        end
        imgui.tree_pop()
    end
end

function M.frame(t)
    local ok = pcall(function()
        t = t or now()
        if not prefs_loaded then M.load_prefs() end
        M.poll(t)
        draw_console(t)
    end)
    if not ok then st.errors = st.errors + 1 end
end

function M.install()
    if re and re.on_frame then re.on_frame(function() M.frame() end) end
    if re and re.on_draw_ui then re.on_draw_ui(function() pcall(M.draw_ui) end) end
end

return M
