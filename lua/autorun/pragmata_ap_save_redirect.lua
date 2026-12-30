-- Save redirect: points the game's save folder at a launcher-made copy for one session, so play never touches
-- the real saves. The source ships with REDIRECT_ENABLED = false; launcher/install.py flips it to true in the
-- installed copy.
-- It acts only when the deployed copy is enabled and reframework/data/pragmata_ap/save_redirect.json validates
-- strictly (schema pragmata.save_redirect/1, a directory name matching ./win64_ap_<id>, a fresh created_utc).
-- A missing, invalid or stale flag file means no game call, no hook and no callback; only the status file is
-- written, and the flag file is never modified (the launcher owns it). Outputs: log lines
-- "[pragmata_ap.save_redirect] ..." and save_redirect_status.json (schema pragmata.save_redirect_status/1).
-- Safety: the only setter is the static set_SaveMountPath, called once through its verified method definition;
-- no field writes, no memory writes, no SKIP_ORIGINAL; every SDK call is pcall-wrapped; no singleton handle is
-- kept across frames.

local REDIRECT_ENABLED = false

if not REDIRECT_ENABLED then return { enabled = false } end

local GUARD_KEY = "__PRAGMATA_AP_SAVE_REDIRECT_V1__"
do
    local existing = rawget(_G, GUARD_KEY)
    if existing ~= nil then return existing end
end

local PREFIX = "[pragmata_ap.save_redirect] "
local FLAG_PATH = "pragmata_ap/save_redirect.json"
local STATUS_PATH = "pragmata_ap/save_redirect_status.json"
local FLAG_SCHEMA = "pragmata.save_redirect/1"
local STATUS_SCHEMA = "pragmata.save_redirect_status/1"
local DEFAULT_DIR = "./win64_save"
local T_SERVICE = "via.storage.saveService.SaveService"
local T_MGR = "app.SaveDataManager"
local MAX_FLAG_BYTES, MAX_STR = 4096, 200
-- Late-load guard: scripts normally load around clock 10 s and the first system-save I/O comes around 22 s. Past
-- this clock the system data may already have been read from win64_save, so the setter is not called.
local LATE_LOAD_CLOCK = 20
-- Flag freshness window in seconds (UTC): older than 24 h or more than 10 min in the future means "stale_flag".
local FLAG_MAX_AGE_S, FLAG_MAX_FUTURE_S = 24 * 3600, 600
-- Read-back cadence: every EARLY_EVERY s during the first EARLY_WINDOW s (the system load follows the script load
-- by about 12 s), then every READBACK_EVERY s.
local EARLY_EVERY, EARLY_WINDOW, READBACK_EVERY, MAX_READBACKS, MAX_REAPPLY = 2, 60, 10, 32, 3
local MAX_EVENTS, MAX_LOG_QUEUE, MAX_WRITES, MAX_ERRORS = 64, 64, 300, 24
local FLAG_KEYS = { schema = true, dir = true, nonce = true, created_utc = true }
local HOOKS = {
    { name = "loadSystemData", params = 0 },
    { name = "applyLoadedSystemSaveData", params = 0 },
    { name = "saveSystemData", params = 0 },
    { name = "loadGameData", params = 1, arg = 3, as = "slot" },
    { name = "applyLoadedGameSaveData", params = 0 },
    { name = "saveGameData", params = 1, arg = 3, as = "slot" },
    { name = "notifyProcessResult", params = 3, arg = 4, as = "result" },
}

local S = {
    schema = STATUS_SCHEMA, enabled = true, state = "starting", flag = { path = FLAG_PATH }, set_calls = 0,
    reapply_count = 0, drift_count = 0, readback_count = 0, readbacks = {}, hooks = {}, events = {},
    event_counts = {}, errors = {}, writes = 0, frame = 0,
}
-- keep_ms holds every managed string handed to the setter for the whole session (at most 1 + MAX_REAPPLY), in case
-- the native side keeps the pointer.
local H = { md_get = nil, md_set = nil, md_dirpath = nil, mgr_ok = {}, pending = {}, next_readback = nil, keep_ms = {} }
local LOGQ = {}
local M = { enabled = true, state = S }
rawset(_G, GUARD_KEY, M)

-- Helpers.
-- Wall clock from os.time() with no argument (POSIX epoch, UTC); nil when it is missing, raises or is not a number.
local function now()
    if type(os) ~= "table" or type(os.time) ~= "function" then return nil end
    local ok, t = pcall(os.time)
    if ok and type(t) == "number" and t == t and t > -math.huge and t < math.huge then return t end
    return nil
end
local function clk() local ok, t = pcall(os.clock); return ok and t or nil end
local function err(where, e)
    if #S.errors >= MAX_ERRORS then return end
    S.errors[#S.errors + 1] = { where = where, error = string.sub(tostring(e), 1, MAX_STR), frame = S.frame }
end
local function log_line(s)
    if type(log) == "table" and type(log.info) == "function" then pcall(log.info, PREFIX .. s) end
end

local function esc(s)
    return (tostring(s):gsub('[%c"\\]', function(c)
        local m = { ['"'] = '\\"', ["\\"] = "\\\\", ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t" }
        return m[c] or string.format("\\u%04x", c:byte())
    end))
end
local function enc(v, depth)
    depth = depth or 0
    local t = type(v)
    if v == nil then return "null"
    elseif t == "boolean" then return v and "true" or "false"
    elseif t == "number" then
        if v ~= v or v == math.huge or v == -math.huge then return "null" end
        if v == math.floor(v) and math.abs(v) < 2 ^ 53 then return string.format("%d", v) end
        return string.format("%.9g", v)
    elseif t == "string" then return '"' .. esc(v) .. '"'
    elseif t == "table" then
        if depth > 8 then return '"<deep>"' end
        if #v > 0 then
            local out = {}
            for i = 1, #v do out[i] = enc(v[i], depth + 1) end
            return "[" .. table.concat(out, ",") .. "]"
        end
        local keys = {}
        for k in pairs(v) do keys[#keys + 1] = tostring(k) end
        if #keys == 0 then return "{}" end
        table.sort(keys)
        local out = {}
        for _, k in ipairs(keys) do out[#out + 1] = '"' .. esc(k) .. '":' .. enc(v[k], depth + 1) end
        return "{" .. table.concat(out, ",") .. "}"
    end
    return '"<' .. t .. '>"'
end

local function write_status()
    if S.writes >= MAX_WRITES then return end
    S.writes = S.writes + 1
    local eok, body = pcall(enc, S)
    if not eok then err("encode", body); return end
    -- Overwrite in place: os.rename is nil in REFramework's Lua.
    local ok, fh = pcall(io.open, STATUS_PATH, "w")
    if not ok or fh == nil then
        if not S.status_write_failed then S.status_write_failed = true; log_line("cannot open " .. STATUS_PATH) end
        return
    end
    local wok, wret, werr = pcall(fh.write, fh, body)
    local cok, cret = pcall(fh.close, fh)
    if not wok then
        err("write", wret)
    elseif wret == nil then
        err("write", werr)
    elseif not cok then
        err("close", cret)
    end
end

-- Flag file: read only, validated strictly.
local function valid_token(s, min_len, max_len)
    return type(s) == "string" and #s >= min_len and #s <= max_len and s:match("^[A-Za-z0-9_%-]+$") ~= nil
end

-- dir must be "./win64_ap_" plus 1 to 40 chars of [A-Za-z0-9_-]: never win64_save, absolute, "..", or with separators.
local function valid_dir(d)
    if type(d) ~= "string" then return false, "dir_not_string" end
    local id = d:match("^%./win64_ap_(.*)$")
    if id == nil then return false, "dir_prefix" end
    if not valid_token(id, 1, 40) then return false, "dir_id" end
    return true
end

-- Converts "YYYYMMDDTHHMMSSZ" (UTC) to POSIX epoch seconds, or nil unless it is a real calendar instant in 2000..2199.
-- Integer arithmetic only (days-from-civil, proleptic Gregorian), so no local time, DST or time zone is involved.
local function utc_epoch(s)
    if type(s) ~= "string" then return nil end
    local Y, Mo, D, h, mi, sec = s:match("^(%d%d%d%d)(%d%d)(%d%d)T(%d%d)(%d%d)(%d%d)Z$")
    if Y == nil then return nil end
    local y, m, d = tonumber(Y), tonumber(Mo), tonumber(D)
    h, mi, sec = tonumber(h), tonumber(mi), tonumber(sec)
    if y < 2000 or y > 2199 or m < 1 or m > 12 or h > 23 or mi > 59 or sec > 59 then return nil end
    local leap = (y % 4 == 0 and y % 100 ~= 0) or y % 400 == 0
    local dim = ({ 31, leap and 29 or 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31 })[m]
    if d < 1 or d > dim then return nil end
    local yy = (m <= 2) and (y - 1) or y
    local era = math.floor(yy / 400)
    local yoe = yy - era * 400
    local doy = math.floor((153 * ((m + 9) % 12) + 2) / 5) + d - 1
    local doe = yoe * 365 + math.floor(yoe / 4) - math.floor(yoe / 100) + doy
    local days = era * 146097 + doe - 719468
    return days * 86400 + h * 3600 + mi * 60 + sec
end
M._utc_epoch = utc_epoch

-- Freshness of a validated flag: returns the age in seconds and nil when fresh, or a reason when stale or undecidable.
local function flag_age(created_epoch)
    local t = now()
    if t == nil then return nil, "clock_unavailable" end
    local age = t - created_epoch
    if age > FLAG_MAX_AGE_S then return age, "expired" end
    if age < -FLAG_MAX_FUTURE_S then return age, "future" end
    return age, nil
end

-- The flag is fresh when created_utc is at most FLAG_MAX_AGE_S old and at most FLAG_MAX_FUTURE_S ahead;
-- otherwise "stale_flag", so a launcher crash cannot leave a later plain Steam start redirected. The age is
-- UTC arithmetic against os.time() (os.date and os.time{...} use local time); without os.time it is stale.
local function read_flag()
    local F = S.flag
    local ok, fh = pcall(io.open, FLAG_PATH, "r")
    if not ok or fh == nil then F.present = false; return nil, "absent" end
    F.present = true
    local rok, text = pcall(fh.read, fh, "*a")
    pcall(fh.close, fh)
    if not rok or type(text) ~= "string" then return nil, "unreadable" end
    F.bytes = #text
    if #text == 0 or #text > MAX_FLAG_BYTES then return nil, "size" end
    if type(json) ~= "table" or type(json.load_string) ~= "function" then return nil, "json_unavailable" end
    local jok, t = pcall(json.load_string, text)
    if not jok or type(t) ~= "table" then return nil, "json_invalid" end
    for k in pairs(t) do
        if type(k) ~= "string" or not FLAG_KEYS[k] then return nil, "unknown_key" end
    end
    if t.schema ~= FLAG_SCHEMA then return nil, "schema" end
    local dok, dwhy = valid_dir(t.dir)
    if not dok then return nil, dwhy end
    if not valid_token(t.nonce, 8, 64) then return nil, "nonce" end
    if type(t.created_utc) ~= "string" or t.created_utc:match("^%d%d%d%d%d%d%d%dT%d%d%d%d%d%dZ$") == nil then
        return nil, "created_utc"
    end
    local created_epoch = utc_epoch(t.created_utc)
    if created_epoch == nil then return nil, "created_utc" end    -- not a real calendar date (month 13, Feb 30)
    F.dir, F.nonce, F.created_utc = t.dir, t.nonce, t.created_utc
    return { dir = t.dir, nonce = t.nonce, created_utc = t.created_utc, created_epoch = created_epoch }, nil
end

-- SaveService metadata and static calls.
local function meta_of(td, name)
    local ok, md = pcall(function() return td:get_method(name) end)
    if not ok or md == nil then return nil, { exists = false } end
    local m = { exists = true }
    local pok, np = pcall(function() return md:get_num_params() end)
    if pok and type(np) == "number" then m.params = np end
    local sok, st = pcall(function() return md:is_static() end)
    if sok and type(st) == "boolean" then m.static = st end
    local rok, rt = pcall(function() return md:get_return_type():get_full_name() end)
    if rok and type(rt) == "string" then m.return_type = rt end
    local aok, p1 = pcall(function() return md:get_param_types()[1]:get_full_name() end)
    if aok and type(p1) == "string" then m.param1_type = p1 end
    return md, m
end

local function resolve_meta()
    local ok, td = pcall(sdk.find_type_definition, T_SERVICE)
    if not ok or td == nil then return false, "type_not_found" end
    local g, gm = meta_of(td, "get_SaveMountPath")
    local s, sm = meta_of(td, "set_SaveMountPath")
    local dp, dm = meta_of(td, "get_SaveDirectoryPath")      -- logged only, never set
    S.meta = { get_SaveMountPath = gm, set_SaveMountPath = sm, get_SaveDirectoryPath = dm }
    if g == nil or gm.static ~= true or gm.params ~= 0 or gm.return_type ~= "System.String" then
        return false, "getter_metadata"
    end
    if s == nil or sm.static ~= true or sm.params ~= 1 or sm.param1_type ~= "System.String" then
        return false, "setter_metadata"
    end
    H.md_get, H.md_set = g, s
    if dp ~= nil and dm.static == true and dm.params == 0 then H.md_dirpath = dp end
    return true
end

-- Returns a Lua string, or a managed System.String converted with ToString (only when the type is System.String).
local function as_string(v)
    if type(v) == "string" then return v, "string" end
    if v == nil then return nil, "nil" end
    local tok, tn = pcall(function() return v:get_type_definition():get_full_name() end)
    if tok and tn == "System.String" then
        local ok, s = pcall(function() return v:call("ToString") end)
        if ok and type(s) == "string" then return s, "managed_string" end
    end
    return nil, type(v)
end

local function get_static(md)
    if md == nil then return nil, "no_method" end
    local ok, v = pcall(function() return md:call(nil) end)
    if not ok then err("getter", v); return nil, "error" end
    return as_string(v)
end

local function set_mount(dir)
    if type(sdk.create_managed_string) ~= "function" then return false, "create_managed_string_unavailable" end
    local mok, ms = pcall(sdk.create_managed_string, dir)
    if not mok or ms == nil then return false, "create_managed_string_failed" end
    H.keep_ms[#H.keep_ms + 1] = ms
    S.kept_strings = #H.keep_ms
    S.set_calls = S.set_calls + 1
    local ok, e = pcall(function() return H.md_set:call(nil, ms) end)
    if not ok then err("setter", e); return false, "setter_error" end
    return true
end

-- Reads a boolean getter on a fresh SaveDataManager singleton; false or nil (unknown) blocks a re-apply.
local function mgr_bool(name)
    local ok, mgr = pcall(sdk.get_managed_singleton, T_MGR)
    if not ok or mgr == nil then return nil end
    if H.mgr_ok[name] == nil then
        local tok, td = pcall(sdk.find_type_definition, T_MGR)
        if not tok or td == nil then return nil end
        local md, m = meta_of(td, name)
        if md == nil or m.params ~= 0 or m.static ~= false then return nil end
        H.mgr_ok[name] = true
    end
    local bok, b = pcall(function() return mgr:call(name) end)
    if bok and type(b) == "boolean" then return b end
    return nil
end

local function busy() return mgr_bool("get_IsBusy") end

-- Log-only hooks.
local function int_of(v)
    local n = v
    if type(n) ~= "number" and type(sdk.to_int64) == "function" then
        local ok, x = pcall(sdk.to_int64, v)
        n = ok and x or nil
    end
    if type(n) ~= "number" then return nil end
    n = math.floor(n) % 4294967296
    if n >= 2147483648 then n = n - 4294967296 end
    return n
end

local function record_event(h)
    S.event_counts[h.name] = (S.event_counts[h.name] or 0) + 1
    local e = { kind = h.name, clock = clk(), time = now(), frame = S.frame }
    if h.as ~= nil then e[h.as] = H.pending[h.name] end
    if #S.events < MAX_EVENTS then S.events[#S.events + 1] = e end
    if #LOGQ < MAX_LOG_QUEUE then LOGQ[#LOGQ + 1] = e end
end

local function install_hooks()
    local ok, td = pcall(sdk.find_type_definition, T_MGR)
    if not ok or td == nil then S.hooks_status = "type_not_found"; return end
    S.hooks_status = "attempted"
    local CALL = nil
    pcall(function() CALL = sdk.PreHookResult.CALL_ORIGINAL end)
    for _, h in ipairs(HOOKS) do
        local md, m = meta_of(td, h.name)
        if md == nil then S.hooks[h.name] = "no_method"
        elseif m.params ~= h.params then S.hooks[h.name] = "param_mismatch:" .. tostring(m.params)
        else
            local hh = h
            local pre = function(args)
                if hh.arg ~= nil then pcall(function() H.pending[hh.name] = int_of(args[hh.arg]) end) end
                return CALL
            end
            local post = function(retval)
                pcall(record_event, hh)
                return retval
            end
            local hok, herr = pcall(sdk.hook, md, pre, post)
            S.hooks[h.name] = hok and "installed" or ("hook_failed: " .. string.sub(tostring(herr), 1, MAX_STR))
        end
    end
end

-- Periodic read-back and bounded re-apply.
local function readback(tag)
    local v, vt = get_static(H.md_get)
    S.readback_count = S.readback_count + 1
    local r = { tag = tag, clock = clk(), time = now(), frame = S.frame, value = v, type = vt }
    if #S.readbacks >= MAX_READBACKS then table.remove(S.readbacks, 1) end
    S.readbacks[#S.readbacks + 1] = r
    return v, r
end

local function check_drift()
    local v, r = readback("periodic")
    if v == S.flag.dir then return end
    S.drift_count = S.drift_count + 1
    S.drift_during_session = true
    log_line("DRIFT: SaveMountPath read back " .. enc(v) .. " instead of " .. enc(S.flag.dir))
    r.drift = true
    if v ~= DEFAULT_DIR then
        log_line("drift to " .. enc(v) .. " (not the default): not re-applied")
        return
    end
    if S.reapply_count >= MAX_REAPPLY then
        log_line("drift to the default: re-apply cap reached (" .. MAX_REAPPLY .. ")")
        return
    end
    local b = busy()
    if b ~= false then
        log_line("drift to the default: SaveDataManager busy or unknown (" .. tostring(b) .. "), re-apply deferred")
        return
    end
    S.reapply_count = S.reapply_count + 1
    local ok, why = set_mount(S.flag.dir)
    local after = readback("after_reapply")
    log_line(string.format("drift to the default: re-applied #%d ok=%s%s readback=%s", S.reapply_count, tostring(ok),
        why and (" " .. why) or "", enc(after)))
end

local function on_frame()
    S.frame = S.frame + 1
    local c = clk()
    if type(c) == "number" and H.next_readback ~= nil and c >= H.next_readback then
        local early = type(S.load_clock) == "number" and (c - S.load_clock) < EARLY_WINDOW
        H.next_readback = c + (early and EARLY_EVERY or READBACK_EVERY)
        check_drift()
        S.dirty = true
    end
    while #LOGQ > 0 do
        local e = table.remove(LOGQ, 1)
        local v = readback("event:" .. e.kind)
        e.dir_after = v
        log_line(string.format("event %s clock=%s frame=%d%s%s dir_after=%s", e.kind, tostring(e.clock), e.frame,
            e.slot ~= nil and (" slot=" .. e.slot) or "", e.result ~= nil and (" result=" .. e.result) or "", enc(v)))
        S.dirty = true
    end
    if S.dirty then S.dirty = false; write_status() end
end

M._on_frame = on_frame
M._keep_ms = H.keep_ms

-- Script load.
-- get_SaveMountPath must be "./win64_save" (or already our dir after a script reset). The load is refused as
-- "refused_late_load" when the load clock is above LATE_LOAD_CLOCK or system data is already appliable, since
-- saves may then have been read from win64_save; launch the game cold. Then set_SaveMountPath(dir) is called
-- once and read back. A periodic read-back re-applies a drift back to "./win64_save" at most MAX_REAPPLY
-- times, only while get_IsBusy() is false.
local function start()
    S.load_clock, S.load_time = clk(), now()
    local cfg, why = read_flag()
    if cfg == nil then
        S.state, S.reason = "inactive", why
        log_line("inactive: flag " .. tostring(why) .. " (vanilla, no game call)")
        return false
    end
    -- Check freshness before any SDK access: a leftover flag (launcher crash) must leave a later plain start vanilla.
    local age, stale = flag_age(cfg.created_epoch)
    S.flag.age_s = age
    if stale ~= nil then
        S.state, S.reason = "stale_flag", stale
        log_line(string.format("stale_flag: %s created_utc=%s age_s=%s window=[-%d,+%d] (vanilla, no game call)", stale,
            cfg.created_utc, tostring(age), FLAG_MAX_FUTURE_S, FLAG_MAX_AGE_S))
        return false
    end
    log_line(string.format("flag ok dir=%s nonce=%s created_utc=%s age_s=%s", cfg.dir, cfg.nonce, cfg.created_utc,
        tostring(age)))
    if type(sdk) ~= "table" then S.state, S.reason = "refused", "sdk_unavailable"; return false end
    local mok, mwhy = resolve_meta()
    if not mok then
        S.state, S.reason = "refused", mwhy
        log_line("refused: " .. tostring(mwhy))
        return false
    end
    S.system_appliable_at_start = mgr_bool("get_IsAppliableSystemData")
    local before, btype = get_static(H.md_get)
    S.before, S.before_type = before, btype
    S.dirpath_before = (get_static(H.md_dirpath))
    if before == cfg.dir then
        S.state, S.applied, S.after, S.after_type = "already_set", true, before, btype
    elseif type(S.load_clock) ~= "number" or S.load_clock > LATE_LOAD_CLOCK or S.system_appliable_at_start == true then
        S.state, S.reason = "refused_late_load", "late_load"
        log_line(string.format(
            "refused_late_load: load_clock=%s system_appliable=%s (launch cold; never reset scripts)",
            tostring(S.load_clock), tostring(S.system_appliable_at_start)))
        return false
    elseif before ~= DEFAULT_DIR then
        S.state, S.reason = "refused", "unexpected_before"
        log_line("refused: SaveMountPath before = " .. enc(before) .. " (" .. tostring(btype) .. ")")
        return false
    else
        local sok, swhy = set_mount(cfg.dir)
        if not sok then
            S.state, S.reason = "refused", swhy
            log_line("refused: " .. tostring(swhy))
            return false
        end
        local after, atype = get_static(H.md_get)
        S.after, S.after_type = after, atype
        S.applied = after == cfg.dir
        S.state = S.applied and "applied" or "readback_mismatch"
    end
    S.dirpath_after = (get_static(H.md_dirpath))
    log_line(string.format("%s mount_before=%s mount_after=%s directory_path=%s->%s clock=%s", S.state, enc(S.before),
        enc(S.after), enc(S.dirpath_before), enc(S.dirpath_after), tostring(S.load_clock)))
    return S.applied == true
end

local ok_start, active = pcall(start)
if not ok_start then err("start", active); S.state = "error"; active = false end
if active then
    pcall(install_hooks)
    local c = clk()
    H.next_readback = type(c) == "number" and (c + EARLY_EVERY) or nil
    if type(re) == "table" and type(re.on_frame) == "function" then
        pcall(re.on_frame, function()
            local ok, e = pcall(on_frame)
            if not ok then err("frame", e) end
        end)
    end
end
write_status()

return M
