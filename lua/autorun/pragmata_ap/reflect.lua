-- Safe, read-only helpers around the REFramework object model.
-- Every engine access runs under pcall and fails closed: a failed read gives
-- nil (or an explicit "unknown" shape), never a guess. Nothing here writes
-- game state.

local M = {}

local unpack = table.unpack or unpack

M.MAX_ELEMENTS = 4096
M.last_oversize = nil

local TYPE_RETRY_SECONDS = 5
local UNREADABLE_RUN_LIMIT = 8

-- Basic access ---------------------------------------------------------------

function M.safe(fn)
    local ok, value = pcall(fn)
    if ok then return value end
    return nil
end
local safe = M.safe

-- Calls obj:name(...) and returns its first result, or nil on any failure.
local function ask(obj, name, ...)
    local n = select("#", ...)
    if n == 0 then
        return safe(function() return obj[name](obj) end)
    elseif n == 1 then
        local a = ...
        return safe(function() return obj[name](obj, a) end)
    end
    local args = { ... }
    return safe(function() return obj[name](obj, unpack(args, 1, n)) end)
end

function M.call(method_def, this, ...)
    if method_def == nil then return nil end
    local args = { ... }
    local n = select("#", ...)
    return safe(function() return method_def:call(this, unpack(args, 1, n)) end)
end

function M.singleton(name)
    return safe(function() return sdk.get_managed_singleton(name) end)
end

function M.field(obj, name)
    if obj == nil then return nil end
    return ask(obj, "get_field", name)
end

function M.method(type_def, signature)
    if type_def == nil then return nil end
    return ask(type_def, "get_method", signature)
end

-- Type lookup ----------------------------------------------------------------

local known_types = {}
local retry_after = {}

local function now()
    local t = safe(function() return os.clock() end)
    if type(t) == "number" then return t end
    return 0
end

-- Resolves a type by full name. Successes are kept; failures are retried at
-- most every few seconds so a type that appears later is still found.
function M.td(name)
    local known = known_types[name]
    if known ~= nil then return known end
    local wait_until = retry_after[name]
    if wait_until ~= nil and now() < wait_until then return nil end
    local found = safe(function() return sdk.find_type_definition(name) end)
    if found ~= nil then
        known_types[name] = found
        retry_after[name] = nil
        return found
    end
    retry_after[name] = now() + TYPE_RETRY_SECONDS
    return nil
end

-- One immediate lookup without cache or throttle.
function M.td_raw(name)
    return safe(function() return sdk.find_type_definition(name) end)
end

-- Numbers --------------------------------------------------------------------

local BOXED_FIELDS = { "m_value", "value__", "mValue" }

-- Converts an engine value to a Lua number: plain numbers, boxed primitives,
-- raw pointers and numeric text. Any other managed object gives nil, so an
-- object address can never be mistaken for a value.
function M.to_int(value)
    if value == nil then return nil end
    local kind = type(value)
    if kind == "number" then return value end
    if kind == "boolean" then return nil end

    for _, name in ipairs(BOXED_FIELDS) do
        local inner = ask(value, "get_field", name)
        if type(inner) == "number" then return inner end
    end
    if ask(value, "get_type_definition") ~= nil then return nil end

    local converted = safe(function() return sdk.to_int64(value) end)
    if type(converted) == "number" then return converted end
    return safe(function() return tonumber(tostring(value)) end)
end
local to_int = M.to_int

-- Guid text -------------------------------------------------------------------

local U32, U16, U8 = 4294967296, 65536, 256

local function guid_layout(first, second, third, tail)
    local layout = { { first, U32 }, { second, U16 }, { third, U16 } }
    for _, name in ipairs(tail) do layout[#layout + 1] = { name, U8 } end
    return layout
end

local CURRENT_GUID_LAYOUT = guid_layout("mData1", "mData2", "mData3", {
    "mData4_0", "mData4_1", "mData4_2", "mData4_3",
    "mData4_4", "mData4_5", "mData4_6", "mData4_7" })
local LEGACY_GUID_LAYOUT = guid_layout("_a", "_b", "_c", {
    "_d", "_e", "_f", "_g", "_h", "_i", "_j", "_k" })

local GUID_FORMAT = "%08x-%04x-%04x-%02x%02x-%02x%02x%02x%02x%02x%02x"

-- Reads every field of one layout; any unreadable field gives nil.
local function read_guid_parts(guid, layout)
    local parts = {}
    for i, spec in ipairs(layout) do
        local value = to_int(M.field(guid, spec[1]))
        if value == nil then return nil end
        if value ~= value or value == math.huge or value == -math.huge then return nil end
        parts[i] = math.floor(value) % spec[2]
    end
    return parts
end

-- Renders a System.Guid object as lowercase 8-4-4-4-12 hex, or nil when its
-- fields cannot all be read. The old field layout is used only when the
-- current one is entirely absent.
function M.guid_string(guid)
    if guid == nil then return nil end
    local layout = CURRENT_GUID_LAYOUT
    if to_int(M.field(guid, "mData1")) == nil then layout = LEGACY_GUID_LAYOUT end
    local parts = read_guid_parts(guid, layout)
    if parts == nil then return nil end
    return string.format(GUID_FORMAT, unpack(parts))
end

-- Type metadata ----------------------------------------------------------------

function M.type_of(obj)
    if obj == nil then return nil end
    return ask(obj, "get_type_definition")
end

function M.type_full_name(type_def)
    if type_def == nil then return nil end
    local name = ask(type_def, "get_full_name")
    if type(name) == "string" then return name end
    return nil
end
local type_full_name = M.type_full_name

function M.runtime_type_name(obj)
    return type_full_name(M.type_of(obj))
end

local function find_field(type_def, field_name)
    if type_def == nil or field_name == nil then return nil end
    return ask(type_def, "get_field", field_name)
end

function M.field_type_def(type_def, field_name)
    local f = find_field(type_def, field_name)
    if f == nil then return nil end
    return ask(f, "get_type")
end

function M.field_type_name(type_def, field_name)
    return type_full_name(M.field_type_def(type_def, field_name))
end

-- Declared field names of a type, capped (default 64). Marked truncated when
-- more existed and incomplete when the list could not be read.
function M.field_names(type_def, cap)
    cap = cap or 64
    local names = {}
    local fields = type_def ~= nil and ask(type_def, "get_fields") or nil
    if fields == nil then
        names.incomplete = true
        return names
    end
    local walked = pcall(function()
        for _, f in ipairs(fields) do
            local name = ask(f, "get_name")
            if type(name) == "string" then
                if #names >= cap then
                    names.truncated = true
                    break
                end
                names[#names + 1] = name
            end
        end
    end)
    if not walked then names.incomplete = true end
    return names
end

function M.field_meta(type_def, field_name)
    local f = find_field(type_def, field_name)
    if f == nil then return { name = nil, type = nil } end
    local name = ask(f, "get_name")
    if type(name) ~= "string" then name = nil end
    return { name = name, type = type_full_name(ask(f, "get_type")) }
end

local function is_valid_offset(value)
    return type(value) == "number" and value >= 0 and value < math.huge
        and value == math.floor(value)
end

-- Declared layout of a field: type, byte offset and static flag. No field
-- value is read.
function M.field_layout_meta(type_def, field_name)
    local f = find_field(type_def, field_name)
    if f == nil then return { present = false, offset_known = false } end
    local offset = ask(f, "get_offset_from_base")
    if not is_valid_offset(offset) then offset = nil end
    local static = ask(f, "is_static")
    if type(static) ~= "boolean" then static = nil end
    return {
        present = true,
        type = type_full_name(ask(f, "get_type")),
        offset = offset,
        offset_known = offset ~= nil,
        is_static = static,
    }
end

-- Methods -----------------------------------------------------------------------

-- Parameter type names of a method (default cap 8). Unreadable types are
-- skipped; count still reports the real arity.
function M.method_param_type_names(method_def, cap)
    cap = cap or 8
    local info = { names = {} }
    if method_def == nil then return info end
    local count = ask(method_def, "get_num_params")
    if type(count) == "number" then info.count = count end
    local types = ask(method_def, "get_param_types")
    if types == nil then return info end
    pcall(function()
        for _, t in ipairs(types) do
            if #info.names >= cap then break end
            local name = type_full_name(t)
            if name ~= nil then info.names[#info.names + 1] = name end
        end
    end)
    return info
end

-- Parameter names by position; an unreadable name stays a hole.
local function positional_param_names(method_def, arity, cap)
    local names = ask(method_def, "get_param_names")
    if type(names) ~= "table" then return {}, false end
    local out = {}
    for i = 1, math.min(arity or #names, cap) do
        if type(names[i]) == "string" then out[i] = names[i] end
    end
    return out, true
end

local function describe_overload(method_def, name, cap)
    local info = M.method_param_type_names(method_def, cap)
    local names, available = positional_param_names(method_def, info.count, cap)
    return {
        name = name,
        param_count = info.count,
        param_types = info.names,
        param_names = names,
        param_names_available = available,
    }
end

-- Lists the overloads of one method name on a type, bounded by how many
-- definitions are examined and how many matches are reported.
function M.method_overloads(type_def, want_name, max_defs, max_matches)
    max_defs = max_defs or 256
    max_matches = max_matches or 8
    local result = { matches = {}, walked = 0, walk_truncated = false,
                     match_truncated = false, incomplete = false }
    local methods = (type_def ~= nil and want_name ~= nil) and ask(type_def, "get_methods") or nil
    if methods == nil then
        result.incomplete = true
        return result
    end
    local walked = pcall(function()
        for _, m in ipairs(methods) do
            if result.walked >= max_defs then
                result.walk_truncated = true
                break
            end
            result.walked = result.walked + 1
            local name = ask(m, "get_name")
            if name == want_name then
                if #result.matches >= max_matches then
                    result.match_truncated = true
                    break
                end
                result.matches[#result.matches + 1] = describe_overload(m, name, max_matches)
            end
        end
    end)
    if not walked then result.incomplete = true end
    return result
end

-- Compares a candidate's parameter types with the wanted ones. Returns
-- "match", "mismatch" or "unknown" (some type could not be read).
local function compare_param_types(method_def, wanted)
    if #wanted == 0 then return "match" end
    local types = ask(method_def, "get_param_types")
    if types == nil then return "unknown" end
    local unknown = false
    for i, want in ipairs(wanted) do
        local name = type_full_name(safe(function() return types[i] end))
        if name == nil then
            unknown = true
        elseif name ~= want then
            return "mismatch"
        end
    end
    return unknown and "unknown" or "match"
end

-- Finds the one method with the given name and ordered parameter types.
-- Returns the method definition and "resolved", or nil and the reason:
-- type_unreadable, no_match, ambiguous, walk_truncated or unknown_params.
function M.resolve_overload(type_def, want_name, want_types, max_defs)
    max_defs = max_defs or 256
    if type_def == nil or want_name == nil or type(want_types) ~= "table" then
        return nil, "type_unreadable"
    end
    local methods = ask(type_def, "get_methods")
    if methods == nil then return nil, "type_unreadable" end

    local found, found_count, unknown, truncated = nil, 0, false, false
    local walked = pcall(function()
        for index, m in ipairs(methods) do
            if index > max_defs then
                truncated = true
                break
            end
            if ask(m, "get_name") == want_name then
                local arity = ask(m, "get_num_params")
                if arity == nil then
                    unknown = true
                elseif arity == #want_types then
                    local verdict = compare_param_types(m, want_types)
                    if verdict == "unknown" then
                        unknown = true
                    elseif verdict == "match" then
                        found, found_count = m, found_count + 1
                        if found_count >= 2 then break end
                    end
                end
            end
        end
    end)
    if not walked then return nil, "type_unreadable" end

    if truncated then return nil, "walk_truncated" end
    if found_count >= 2 then return nil, "ambiguous" end
    if unknown then return nil, "unknown_params" end
    if found_count == 0 then return nil, "no_match" end
    return found, "resolved"
end

-- Bounded collections ----------------------------------------------------------

-- A shared cap on the elements read across several collection reads.
function M.new_budget(limit)
    return { remaining = limit, truncated = false }
end

local function budget_spent(budget, result)
    if budget ~= nil and budget.remaining <= 0 then
        result.truncated = true
        budget.truncated = true
        return true
    end
    return false
end

local function spend(budget)
    if budget ~= nil then budget.remaining = budget.remaining - 1 end
end

-- Accepts a size only when it is a number in 0..MAX_ELEMENTS; otherwise the
-- refused size is remembered.
local function size_allowed(size)
    if type(size) ~= "number" then return false end
    if size < 0 or size > M.MAX_ELEMENTS then
        M.last_oversize = size
        return false
    end
    return true
end

local function array_item(collection, i)
    local direct = safe(function() return collection[i] end)
    if type(direct) == "number" then return direct end
    local boxed = ask(collection, "get_element", i)
    if boxed ~= nil then return boxed end
    return direct
end

local function list_item(collection, i)
    return ask(collection, "call", "get_Item", i)
end

-- Copies indexes 0..size-1 through item_at, skipping unreadable ones. After
-- UNREADABLE_RUN_LIMIT unreadable indexes in a row the copy stops as incomplete.
local function copy_indexed(collection, size, item_at, budget, result)
    local misses = 0
    for i = 0, size - 1 do
        -- The budget is checked before every index, so a trailing run of
        -- unreadable entries after the budget ran out also counts as truncated.
        if budget_spent(budget, result) then return end
        local item = item_at(collection, i)
        if item == nil then
            misses = misses + 1
            if misses >= UNREADABLE_RUN_LIMIT then
                result.incomplete = true
                return
            end
        else
            misses = 0
            result[#result + 1] = item
            spend(budget)
        end
    end
end

local function copy_table(source, budget, result)
    for i = 1, #source do
        if budget_spent(budget, result) then return end
        result[#result + 1] = source[i]
        spend(budget)
    end
end

-- Copies a managed array, a List or a Lua table into a new Lua array. The
-- result carries `truncated` (a cap stopped the copy) and `incomplete` (the
-- read could not be finished, so an empty result is not a confirmed empty
-- collection).
function M.elements(collection, budget)
    local result = {}
    if collection == nil then
        result.incomplete = true
        return result
    end

    local size = ask(collection, "get_size")
    if type(size) == "number" then
        if size_allowed(size) then
            copy_indexed(collection, size, array_item, budget, result)
        else
            result.incomplete = true
        end
        return result
    end

    local count = to_int(ask(collection, "call", "get_Count"))
    if type(count) == "number" then
        if size_allowed(count) then
            copy_indexed(collection, count, list_item, budget, result)
        else
            result.incomplete = true
        end
        return result
    end

    if type(collection) == "table" then
        if size_allowed(#collection) then
            copy_table(collection, budget, result)
        else
            result.incomplete = true
        end
        return result
    end

    result.incomplete = true
    return result
end

-- Reads a collection as elements does, keeps only the entries that convert to
-- numbers and carries the markers over.
function M.numbers(collection, budget)
    local raw = M.elements(collection, budget)
    local out = { truncated = raw.truncated, incomplete = raw.incomplete }
    for _, item in ipairs(raw) do
        local n = to_int(item)
        if n ~= nil then out[#out + 1] = n end
    end
    return out
end

return M
