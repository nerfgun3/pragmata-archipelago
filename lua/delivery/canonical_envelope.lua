-- Pure string helpers for the item delivery runner (item_delivery.lua), which loads this file with loadfile.
-- Does no file IO and touches no SDK, engine, JSON, native code or globals: loading it only returns the table M.
--
-- Two jobs, both of which must agree byte for byte with bridge/run_envelope.py:
--   1. Build the canonical run-token envelope from a run label and the runner's own identity:
--      pragmata.runenv.v2|run=<n>:<v>|rid=<n>:<v>|tok=<n>:<v>|bld=<n>:<v>
--      where <n> is the byte length of <v>. The runner derives its run token this way and never reads one from disk.
--   2. Check a decoded bootstrap or request record against a strict flat grammar: known keys only, bounded ASCII
--      strings, strict integers and booleans, no nested tables, no floats. The runner also scans the raw file text
--      before decoding, because the JSON decoder collapses duplicate keys and hides nesting depth.
--
-- Everything is ASCII only. That keeps the Lua byte length (#) equal to the Python UTF-8 length without the utf8
-- library; a non-ASCII byte is rejected instead of being framed with a length that could differ.

local M = {}

-- Scheme tag and field order; identical to the constants in bridge/run_envelope.py.
M.RUNENV_SCHEME = "pragmata.runenv.v2"
M.RUNENV_FIELDS = { "run", "rid", "tok", "bld" }

-- Field length bounds in bytes (the same as the Python side; for ASCII also the character count).
local FIELD_MIN_LEN = 1
local FIELD_MAX_LEN = 4096
M.FIELD_MIN_LEN = FIELD_MIN_LEN
M.FIELD_MAX_LEN = FIELD_MAX_LEN

-- Sequence number bounds (the same as the Python side).
local SEQ_MIN = 1
local SEQ_MAX = 2 ^ 53
M.SEQ_MIN = SEQ_MIN
M.SEQ_MAX = SEQ_MAX

-- True for a string made only of printable ASCII (0x20 to 0x7E): no control bytes, DEL, NUL or high bytes.
-- The length bounds are applied by is_ascii_field.
local function is_ascii_string(v)
    if type(v) ~= "string" then return false end
    for i = 1, #v do
        local b = string.byte(v, i)
        if b < 0x20 or b > 0x7E then
            return false
        end
    end
    return true
end
M.is_ascii_string = is_ascii_string

-- True for a non-empty, length-bounded ASCII string, the shape every run field and bootstrap string must have.
local function is_ascii_field(v)
    if not is_ascii_string(v) then return false end
    local n = #v
    return n >= FIELD_MIN_LEN and n <= FIELD_MAX_LEN
end
M.is_ascii_field = is_ascii_field

-- True only for a Lua integer; a float such as 2.0 is refused. Without math.type (Lua before 5.3) it fails closed.
local function is_strict_integer(v)
    if type(v) ~= "number" then return false end
    if type(math) ~= "table" or type(math.type) ~= "function" then return false end
    return math.type(v) == "integer"
end
M.is_strict_integer = is_strict_integer

local function is_bounded_sequence(v)
    return is_strict_integer(v) and v >= SEQ_MIN and v <= SEQ_MAX
end
M.is_bounded_sequence = is_bounded_sequence

-- One envelope field, `|<tag>=<bytelen>:<value>`. The value must already be a validated ASCII field. The reader
-- consumes exactly <bytelen> bytes, so a separator inside the value cannot shift the field boundary.
local function runenv_field(tag, value)
    return "|" .. tag .. "=" .. tostring(#value) .. ":" .. value
end

-- Builds the whole run-token envelope (same bytes as the Python builder for ASCII input):
--   pragmata.runenv.v2|run=<n>:<run_label>|rid=<n>:<runner_id>|tok=<n>:<runner_token>|bld=<n>:<build_id>
-- Returns (envelope, nil), or (nil, reason) when a field is not a non-empty bounded ASCII string.
-- The runner calls it with its own minted token and identity; the result is the run token it binds to.
function M.build_run_envelope(run_label, runner_id, runner_token, build_id)
    local fields = {
        { "run_label", run_label },
        { "runner_id", runner_id },
        { "runner_token", runner_token },
        { "build_id", build_id },
    }
    for _, pair in ipairs(fields) do
        if not is_ascii_field(pair[2]) then
            return nil, pair[1] .. " must be a non-empty bounded ASCII string"
        end
    end
    return M.RUNENV_SCHEME
        .. runenv_field("run", run_label)
        .. runenv_field("rid", runner_id)
        .. runenv_field("tok", runner_token)
        .. runenv_field("bld", build_id), nil
end

-- Checks an already-decoded record against a strict flat grammar. Accepts only a flat table of string keys where
-- every key is allowed, every required key is present, and every value is a bounded ASCII string, a strict
-- integer, a boolean or nil. Floats, nested tables, arrays and other types are refused.
-- spec = { allowed = {key=true}, required = {"k1", ...}, strings = {key=true}, integers = {key=true},
--          booleans = {key=true} }; the last three pin an exact type per key. An allowed key in none of them may
-- be any primitive under the same string and integer rules.
-- Returns (true, nil) or (false, reason). Mutates nothing.
function M.check_flat_ascii(record, spec)
    if type(record) ~= "table" then
        return false, "record is not a table"
    end
    local allowed = spec.allowed or {}
    local strings = spec.strings or {}
    local integers = spec.integers or {}
    local booleans = spec.booleans or {}
    -- Each present key must be an allowed string key with a primitive value of the pinned type.
    for k, v in pairs(record) do
        if type(k) ~= "string" then
            return false, "non-string key present (arrays/mixed tables refused)"
        end
        if not allowed[k] then
            return false, "unknown key: " .. k
        end
        local tv = type(v)
        if tv == "table" then
            return false, "nested table/array value for key: " .. k
        end
        if tv == "function" or tv == "userdata" or tv == "thread" then
            return false, "non-primitive value for key: " .. k
        end
        if strings[k] then
            if not is_ascii_field(v) then
                return false, "key " .. k .. " must be a non-empty bounded ASCII string"
            end
        elseif integers[k] then
            if not is_strict_integer(v) then
                return false, "key " .. k .. " must be a strict integer"
            end
        elseif booleans[k] then
            if type(v) ~= "boolean" then
                return false, "key " .. k .. " must be a strict boolean"
            end
        else
            -- Unpinned key: any primitive, but strings stay bounded ASCII and numbers stay integers.
            if tv == "string" then
                if not is_ascii_field(v) then
                    return false, "key " .. k .. " string must be bounded ASCII"
                end
            elseif tv == "number" then
                if not is_strict_integer(v) then
                    return false, "key " .. k .. " number must be a strict integer"
                end
            elseif tv ~= "boolean" and tv ~= "nil" then
                return false, "key " .. k .. " must be a primitive"
            end
        end
    end
    -- Required keys must be present.
    for _, k in ipairs(spec.required or {}) do
        if record[k] == nil then
            return false, "missing required key: " .. k
        end
    end
    return true, nil
end

return M
