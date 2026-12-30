-- save_observer.lua -- optional, log-only save/load completion observer (observer.json key "save_observer").
--
-- Hooks on app.SaveDataManager:
--   notifyProcessResult(SaveLoadRequest, via.storage.saveService.SaveResult, ManagedSaveData)
--       POST: the save/load process finished -> record one completion (kind from the pending
--       start below). Returns retval unchanged.
--   saveGameData(int) / loadGameData(int)   PRE: capture slot + kind ("start" markers only).
--   get_IsBusy() poll: a busy->idle edge with a pending kind is the fallback completion
--       (source "poll") when the notifyProcessResult hook is not installed.
-- Never modifies game state. All callbacks are pcall-wrapped.
local M = {}

local SCHEMA, KEEP, MAX_ERR = 1, 32, 12
local T_MGR = "app.SaveDataManager"

local _enabled = false
local _hook_installed, _hook_target = false, nil
local _sdk = nil
local _attempted = false
local _pending = nil            -- { kind = "save"|"load", slot = int|nil }
local _busy_prev = nil
local _save_count, _load_count = 0, 0
local _saves, _loads, _errors = {}, {}, {}
local _notify_hooked = false

local function now() local ok, t = pcall(os.time); return ok and t or 0 end
local function clk() local ok, t = pcall(os.clock); return ok and t or 0 end

local function err(s)
    if #_errors >= MAX_ERR then return end
    local ok, m = pcall(function() return string.sub((string.gsub(tostring(s), "[%c\127]", " ")), 1, 120) end)
    _errors[#_errors + 1] = ok and m or "err"
end

local function push(list, e)
    list[#list + 1] = e
    if #list > KEEP then table.remove(list, 1) end
end

local function record(kind, slot, source)
    if kind == "load" then
        _load_count = _load_count + 1
        push(_loads, { seq = _load_count, slot = slot, time = now(), clock = clk(), source = source })
    else
        _save_count = _save_count + 1
        push(_saves, { seq = _save_count, slot = slot, time = now(), clock = clk(), source = source })
    end
end

function M.set_enabled(on) _enabled = (on == true); return _enabled end
function M.enabled() return _enabled end

local function int_arg(v)
    if _sdk and _sdk.to_int64 then
        local ok, n = pcall(_sdk.to_int64, v)
        if ok and type(n) == "number" then return math.floor(n) end
    end
    return nil
end

local function hook_one(name, pre, post)
    local ok, td = pcall(_sdk.find_type_definition, T_MGR)
    if not ok or td == nil then err("no_type"); return false end
    local mok, md = pcall(function() return td:get_method(name) end)
    if not mok or md == nil then err("no_method:" .. name); return false end
    local hok = pcall(_sdk.hook, md, pre, post or function(rv) return rv end)
    if not hok then err("hook_failed:" .. name) end
    return hok
end

function M.try_install(deps)
    if not _enabled or _attempted then return end
    _attempted = true
    _sdk = deps and deps.sdk
    if type(_sdk) ~= "table" or type(_sdk.hook) ~= "function" then err("sdk_unavailable"); return end
    local function start_pre(kind)
        return function(args)
            pcall(function() _pending = { kind = kind, slot = int_arg(args[3]) } end)
        end
    end
    hook_one("saveGameData", start_pre("save"))
    hook_one("loadGameData", start_pre("load"))
    _notify_hooked = hook_one("notifyProcessResult", function() end, function(rv)
        pcall(function()
            local p = _pending
            if p then _pending = nil; record(p.kind, p.slot, "hook") end
        end)
        return rv
    end)
    _hook_installed = _notify_hooked
    _hook_target = _notify_hooked and (T_MGR .. ".notifyProcessResult") or nil
end

-- Read-only busy poll; completion fallback used only when the hook is absent.
function M.sample()
    if not _enabled or _notify_hooked or _sdk == nil or type(_sdk.get_managed_singleton) ~= "function" then return end
    local ok, busy = pcall(function()
        local mgr = _sdk.get_managed_singleton(T_MGR)
        if mgr == nil then return nil end
        return mgr:call("get_IsBusy")
    end)
    if not ok or type(busy) ~= "boolean" then return end
    if _busy_prev == true and busy == false and _pending then
        local p = _pending; _pending = nil
        record(p.kind, p.slot, "poll")
    end
    _busy_prev = busy
end

function M.block(boot_id)
    if not _enabled then return nil end
    local saves, loads, errs = {}, {}, {}
    for i, e in ipairs(_saves) do saves[i] = e end
    for i, e in ipairs(_loads) do loads[i] = e end
    for i, e in ipairs(_errors) do errs[i] = e end
    return {
        schema = SCHEMA, enabled = true, boot_id = type(boot_id) == "string" and boot_id or nil,
        hook_installed = _hook_installed, hook_target = _hook_target,
        save_count = _save_count, saves = saves, load_count = _load_count, loads = loads, errors = errs,
    }
end

return M
