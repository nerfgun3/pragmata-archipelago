-- Small shared helpers for the pragmata_ap modules. Requires no other module.
-- Modules alias what they use once at load: local clock = util.clock.

local M = {}

-- os.clock, or 0 when unavailable or not a real number.
function M.clock()
    local ok, t = pcall(os.clock)
    if ok and type(t) == "number" and t == t then return t end
    return 0
end

-- Full type name of a type definition, or nil on any failure.
function M.full_name(td)
    if td == nil then return nil end
    local ok, n = pcall(function() return td:get_full_name() end)
    if ok and type(n) == "string" then return n end
    return nil
end

-- obj:get_field(name) under pcall, nil on any failure.
function M.field(obj, name)
    if obj == nil then return nil end
    local ok, v = pcall(function() return obj:get_field(name) end)
    if ok then return v end
    return nil
end

-- Strict type name: raises when the definition is missing.
function M.type_name(td)
    if td == nil then error("missing type") end
    return td:get_full_name()
end

-- Raises unless o is present and of exactly type t.
function M.receiver(o, t)
    if o == nil then error("absent receiver: " .. t) end
    if M.type_name(o:get_type_definition()) ~= t then error("receiver mismatch: " .. t) end
end

local SEQ_MAX = 9007199254740991 -- 2^53 - 1, JSON-safe

-- value when it is an integer in 1..2^53-1, else nil.
function M.seq_or_nil(value)
    if type(value) ~= "number" or value ~= value or value < 1 or value > SEQ_MAX
        or value ~= math.floor(value) then return nil end
    return value
end

return M
