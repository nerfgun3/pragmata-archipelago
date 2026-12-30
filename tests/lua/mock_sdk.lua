--
-- mock_sdk.lua -- a mocked REFramework environment for testing pragmata_ap
-- Lua modules under plain Lua / Lupa, with NO game and NO REFramework present.
--
-- It installs globals the modules expect (sdk, re, imgui, log, json, os.rename)
-- backed by Lua tables so a test can script exactly what the "engine" returns:
--   * managed objects are plain tables carrying __fields / __methods;
--   * arrays expose get_size()/get_element(i);
--   * type definitions expose get_method(sig);
--   * sdk.find_type_definition / get_managed_singleton read from a registry a
--     test populates.
--
-- Nothing here touches a real game. The point of the tests is to prove the
-- observer's LOGIC (boxed-int coercion, bounded/budgeted scans, UNKNOWN vs
-- false, canonical GUID vs pointer, JSON shape) without a live client.
--
-- This file is a TEST FIXTURE, not shipped game code.

local Mock = {}

-- --------------------------------------------------------------------------
-- Managed-object builders
-- --------------------------------------------------------------------------

-- A boxed primitive: value lives in m_value (how UInt32[]/enum elements come
-- out of get_element in the real SDK).
function Mock.boxed(n, field)
    local o = { __fields = {} }
    o.__fields[field or "m_value"] = n
    function o:get_field(name) return self.__fields[name] end
    function o:get_type_definition() return { __boxed = true } end
    return o
end

-- A managed object with named fields (and optional methods).
function Mock.object(fields, methods)
    local o = { __fields = fields or {}, __methods = methods or {} }
    function o:get_field(name) return self.__fields[name] end
    function o:call(name, ...)
        local m = self.__methods[name]
        if m == nil then error("no method " .. tostring(name)) end
        return m(self, ...)
    end
    function o:get_type_definition() return { __obj = true } end
    return o
end

-- A System.Guid-like managed object with the mData value fields set
-- from 16 raw bytes (b1..b16). This mirrors the struct the LIVE engine exposes
-- (observer.json guid-metadata probe): mData1 UInt32 (bytes 1..4 LE), mData2 /
-- mData3 UInt16 (bytes 5..6 / 7..8 LE), mData4_0..mData4_7 Byte (bytes 9..16).
-- guid_string renders its canonical form from these fields; its tostring is
-- deliberately an ADDRESS-like string so a test can prove the code does NOT use
-- tostring. (The legacy _a.._k layout lives in Mock.guid_legacy below, used
-- only by the fallback test.)
function Mock.guid(bytes, address_str)
    local f = {}
    -- mData1: uint32 from bytes 1..4 little-endian; mData2/mData3: uint16;
    -- mData4_0..7: the trailing eight bytes in order.
    f.mData1 = bytes[1] + bytes[2]*256 + bytes[3]*65536 + bytes[4]*16777216
    f.mData2 = bytes[5] + bytes[6]*256
    f.mData3 = bytes[7] + bytes[8]*256
    for i = 0, 7 do f["mData4_" .. i] = bytes[9 + i] end
    local o = { __fields = f }
    function o:get_field(name) return self.__fields[name] end
    function o:get_type_definition() return { __guid = true } end
    local mt = getmetatable(o) or {}
    mt.__tostring = function() return address_str or "0xDEADBEEF" end
    return setmetatable(o, mt)
end

-- A System.Guid-like managed object using the LEGACY upstream _a.._k value
-- fields from 16 raw bytes. Exists ONLY so the fallback path in guid_string
-- (used when the mData layout is entirely absent) can be exercised. _a int32
-- from bytes 1..4 LE; _b,_c int16; _d.._k the trailing eight bytes.
function Mock.guid_legacy(bytes, address_str)
    local f = {}
    f._a = bytes[1] + bytes[2]*256 + bytes[3]*65536 + bytes[4]*16777216
    f._b = bytes[5] + bytes[6]*256
    f._c = bytes[7] + bytes[8]*256
    local names = { "_d", "_e", "_f", "_g", "_h", "_i", "_j", "_k" }
    for i = 1, 8 do f[names[i]] = bytes[8 + i] end
    local o = { __fields = f }
    function o:get_field(name) return self.__fields[name] end
    function o:get_type_definition() return { __guid = true } end
    local mt = getmetatable(o) or {}
    mt.__tostring = function() return address_str or "0xDEADBEEF" end
    return setmetatable(o, mt)
end

-- A managed array over a Lua list. get_element returns BOXED numbers (to force
-- the boxed-int path), unless the element is already a table (object).
function Mock.array(list)
    local a = { __list = list }
    function a:get_size() return #self.__list end
    function a:get_element(i)
        local v = self.__list[i + 1]       -- 0-based in SDK
        if type(v) == "number" then return Mock.boxed(v) end
        return v
    end
    -- indexing a[i] returns nil for numbers so the code falls through to the
    -- boxed get_element path (mirrors builds where [i] boxes).
    return a
end

-- An "oversized" array: reports a huge size but get_element returns nil, to
-- test the MAX_ELEMENTS refusal and MAX_MISSES early stop.
function Mock.oversized_array(reported_size)
    local a = {}
    function a:get_size() return reported_size end
    function a:get_element(_) return nil end
    return a
end

-- A List<T> mock (get_Count / get_Item).
function Mock.list(items)
    local l = { __items = items }
    function l:call(name, ...)
        if name == "get_Count" then return #self.__items end
        if name == "get_Item" then
            local i = select(1, ...)
            return self.__items[i + 1]
        end
        error("list: no method " .. tostring(name))
    end
    return l
end

-- A Dictionary<K, List> mock exposing the _entries/_count backing shape the
-- observer reads directly. `entries_list` is an array of {hashCode=?, key=?,
-- value=?} tables.
function Mock.dict(entries_list)
    local d = {
        __fields = { _entries = nil, _count = #entries_list },
        __entries = entries_list,
    }
    -- _entries is itself an array-like of entry objects.
    local entry_objs = {}
    for i, e in ipairs(entries_list) do
        local eo = { __fields = { hashCode = e.hashCode or 1, key = e.key, value = e.value } }
        function eo:get_field(name) return self.__fields[name] end
        entry_objs[i] = eo
    end
    local entries_arr = { __list = entry_objs }
    function entries_arr:get_size() return #self.__list end
    function entries_arr:get_element(i) return self.__list[i + 1] end
    d.__fields._entries = entries_arr
    function d:get_field(name) return self.__fields[name] end
    -- ContainsKey/get_Item for completeness (observer uses entries directly).
    function d:call(name, key)
        if name == "ContainsKey" then
            for _, e in ipairs(self.__entries) do if e.key == key then return true end end
            return false
        elseif name == "get_Item" then
            for _, e in ipairs(self.__entries) do if e.key == key then return e.value end end
            error("KeyNotFound")
        end
        error("dict: no method " .. tostring(name))
    end
    return d
end

-- A type definition exposing get_method(sig) from a provided map.
function Mock.typedef(method_map)
    local t = { __methods = method_map or {} }
    function t:get_method(sig)
        local m = self.__methods[sig]
        if m == nil then return nil end
        return m
    end
    return t
end

-- A MethodDefinition whose :call(this, ...) runs a Lua fn(this, ...).
function Mock.method(fn)
    local m = {}
    function m:call(this, ...) return fn(this, ...) end
    return m
end

-- --------------------------------------------------------------------------
-- Metadata-capable mocks (for the collectibles.diag introspection tests)
--
-- These mirror the DOCUMENTED REFramework metadata surface the observer's
-- read-only probe uses: RETypeDefinition:get_full_name/get_fields/get_methods,
-- REField:get_name/get_type, REMethodDefinition:get_name/get_num_params/
-- get_param_types, and REManagedObject:get_type_definition. None expose an
-- address/offset getter, mirroring that the probe reads none.
-- --------------------------------------------------------------------------

-- An REField-like object: get_name() -> string, get_type() -> typedef (the
-- field's declared type). `type_def` may be nil (unreadable type).
function Mock.field(name, type_def)
    local f = { __name = name, __type = type_def }
    function f:get_name() return self.__name end
    function f:get_type() return self.__type end
    return f
end

-- An REMethodDefinition-like object exposing metadata: get_name(),
-- get_num_params(), get_param_types() -> list of typedefs. `param_type_defs` is
-- a Lua array of typedef mocks (or nils).
--
-- OPTIONAL `call_fn`: when supplied, the method is also INVOKABLE via
-- :call(this, ...) running call_fn(this, ...). This mirrors a real
-- REMethodDefinition from get_methods(), which is both introspectable AND
-- callable -- needed so the bounded unique-overload resolver fallback
-- (reflect.resolve_overload) can return a method the observer then calls
-- exactly as it would a get_method() result. Metadata-only probe mocks simply
-- omit call_fn (get_methods walks read no behaviour).
--
-- OPTIONAL `param_names`: a Lua array of parameter NAME strings (nil entries
-- allowed to simulate an individually-unreadable name) mirroring the real
-- REMethodDefinition:get_param_names() (verified bound in REFramework's
-- Sdk.cpp). When this argument is OMITTED (nil), get_param_names() is NOT
-- installed at all, mirroring a build/method where the names facility is
-- unavailable -> the observer records param_names_available=false. When it is a
-- table (even empty), get_param_names() returns it. Because a Lua array cannot
-- carry interior nil holes reliably, pass param_names as a 1-based table with
-- explicit indices for holes (e.g. { [1]="a", [3]="c" }); the mock returns it
-- verbatim so the reader sees name[2] as nil (UNKNOWN).
function Mock.method_meta(name, param_type_defs, call_fn, param_names)
    local m = { __name = name, __ptypes = param_type_defs or {}, __call_fn = call_fn,
                __pnames = param_names }
    function m:get_name() return self.__name end
    function m:get_num_params() return #self.__ptypes end
    function m:get_param_types() return self.__ptypes end
    if call_fn ~= nil then
        function m:call(this, ...) return self.__call_fn(this, ...) end
    end
    if param_names ~= nil then
        function m:get_param_names() return self.__pnames end
    end
    return m
end

-- A metadata-rich RETypeDefinition. Options table:
--   full_name : string returned by get_full_name()  (nil => getter absent)
--   fields    : array of Mock.field(...)            (nil => get_fields absent)
--   methods   : array of Mock.method_meta(...)       (for get_methods walk)
--   method_map: { [sig] = MethodDefinition } for get_method(sig) resolution
-- Any getter whose backing option is nil is simply not installed, so the
-- observer's safe wrappers see it as unavailable (-> UNKNOWN), exactly as on a
-- build where that metadata cannot be read.
function Mock.typedef_meta(opts)
    opts = opts or {}
    local t = {
        __full = opts.full_name,
        __fields = opts.fields,
        __methods_list = opts.methods,
        __method_map = opts.method_map or {},
    }
    if opts.full_name ~= nil then
        function t:get_full_name() return self.__full end
    end
    if opts.fields ~= nil then
        function t:get_fields() return self.__fields end
    end
    if opts.methods ~= nil then
        function t:get_methods() return self.__methods_list end
    end
    function t:get_field(name)
        if self.__fields == nil then return nil end
        for _, f in ipairs(self.__fields) do
            if f:get_name() == name then return f end
        end
        return nil
    end
    function t:get_method(sig)
        return self.__method_map[sig]
    end
    return t
end

-- A managed object whose get_type_definition() returns `type_def` (a
-- Mock.typedef_meta). Fields are plain values keyed by name. Mirrors a real
-- REManagedObject for the probe: get_field(name) and get_type_definition().
function Mock.object_typed(fields, type_def)
    local o = { __fields = fields or {}, __td = type_def }
    function o:get_field(name) return self.__fields[name] end
    function o:get_type_definition() return self.__td end
    function o:call(name) error("no method " .. tostring(name)) end
    return o
end

-- --------------------------------------------------------------------------
-- Acquisition-probe (sdk.hook) fixtures
--
-- These mirror the DOCUMENTED REFramework surface the acquire_probe module
-- uses: REMethodDefinition:get_name/is_static/get_num_params/get_param_types/
-- get_return_type, sdk.hook / sdk.PreHookResult / sdk.to_managed_object, and
-- thread.get_hook_storage. The harness lets a test REGISTER a hook and then
-- FIRE scripted invocations (pre -> [original] -> post), capturing the pre
-- return and the post return so the suite can assert: pre always CALL_ORIGINAL,
-- post always returns the exact retval, per-invocation storage isolation under
-- nesting, wrong-`this` handling, and the bounded ring. No game is present.
-- --------------------------------------------------------------------------

-- A type-def's type definition whose get_full_name() returns `full_name`. Used
-- as an _ObjectId/param/return type marker and as the runtime type of a managed
-- object (via Mock.container below). Minimal: only the getter the probe reads.
function Mock.simple_type(full_name)
    local t = {}
    function t:get_full_name() return full_name end
    return t
end

-- The pinned code pointer the acquire_probe's restricted-trial gate requires the
-- LIVE sdk.to_int64(md:get_function()) to equal. MIRRORS acquire_probe.lua's
-- PINNED_CODE_POINTER (0x1401B6E40): a hookable target therefore exposes a
-- get_function() returning this by default, so a VALID attestation's live
-- code-pointer cross-check passes under the mock. Kept here (like the locator
-- suite's own stand-in addresses) so the default target is self-sufficient; a
-- test drives the mismatch/unreadable paths via the fn_value override below. If
-- the probe's pin ever changes, update this to match (the trial suite also reads
-- AP._internals.PINNED_CODE_POINTER directly for its positive assertions).
Mock.PINNED_CODE_POINTER_DEFAULT = 0x1401B6E40

-- The declaring type a hookable target reports from get_declaring_type() by
-- default: the pinned container type. MIRRORS acquire_probe.lua PINNED_TYPE_NAME.
Mock.PINNED_DECLARING_TYPE_DEFAULT = "app.DropItemContainerObject"

-- A hookable REMethodDefinition with the metadata the gate validates:
--   name        : get_name()
--   is_static   : is_static()  (pass a boolean; omit/nil => getter ABSENT, so
--                 the gate sees static-ness as UNKNOWN and fails closed)
--   param_type_names : array of fully-qualified param type-name strings; each
--                 becomes a get_param_types() entry via Mock.simple_type. Pass a
--                 string "UNREADABLE" at a position to simulate a param whose
--                 type name cannot be read (the entry's get_full_name returns
--                 nil). get_num_params() returns #param_type_names.
--   return_type_name : string for get_return_type():get_full_name(); omit/nil
--                 => get_return_type() ABSENT (return metadata UNKNOWN).
--   fn_value    : what get_function() returns, for the restricted-trial gate's
--                 LIVE code-pointer read (sdk.to_int64(md:get_function())). The
--                 default sdk.to_int64 passes a NUMBER straight through, so a
--                 numeric fn_value becomes the live pointer. Semantics:
--                   * omit/nil           => get_function() returns the pinned
--                     Mock.PINNED_CODE_POINTER_DEFAULT (the happy-path address);
--                   * a number           => get_function() returns that address
--                     (use a wrong number to drive a live-pointer MISMATCH);
--                   * the string 'NIL'   => get_function() returns nil (UNKNOWN
--                     live pointer -> the gate's live_code_pointer_unreadable);
--                   * the string 'ABSENT'=> get_function() getter is OMITTED
--                     entirely (also UNKNOWN live pointer).
--   declaring_full : what get_declaring_type():get_full_name() reports, for the
--                 gate's declaring-type cross-check. Semantics:
--                   * omit/nil           => the pinned
--                     Mock.PINNED_DECLARING_TYPE_DEFAULT;
--                   * a type-name string => that declaring type (use a wrong name
--                     to drive a declaring-type MISMATCH);
--                   * the string 'NIL'   => get_declaring_type() returns nil
--                     (declaring type UNREADABLE);
--                   * the string 'ABSENT'=> get_declaring_type() getter OMITTED.
-- (fn_value/declaring_full are additive: callers that do not pass them -- the
-- metadata-gate and synthetic-convention_proof suites -- get a target that also
-- satisfies the live code-pointer/declaring-type checks, which those suites never
-- reach anyway. Mock.locatable_method overrides both getters for the locator.)
function Mock.hookable_method(name, is_static, param_type_names, return_type_name,
                              fn_value, declaring_full)
    local ptypes = {}
    for i, pn in ipairs(param_type_names or {}) do
        if pn == "UNREADABLE" then
            local bad = {}
            function bad:get_full_name() return nil end
            ptypes[i] = bad
        else
            ptypes[i] = Mock.simple_type(pn)
        end
    end
    local m = { __name = name }
    function m:get_name() return self.__name end
    function m:get_num_params() return #ptypes end
    function m:get_param_types() return ptypes end
    if is_static ~= nil then
        function m:is_static() return is_static end
    end
    if return_type_name ~= nil then
        local rt = Mock.simple_type(return_type_name)
        function m:get_return_type() return rt end
    end

    -- get_function() for the LIVE code-pointer read. Default = pinned address.
    if fn_value ~= "ABSENT" then
        local fn
        if fn_value == nil then
            fn = Mock.PINNED_CODE_POINTER_DEFAULT
        elseif fn_value == "NIL" then
            fn = nil
        else
            fn = fn_value
        end
        function m:get_function() return fn end
    end

    -- get_declaring_type() for the declaring-type cross-check. Default = pinned
    -- container type. Returns a type-def-like object whose get_full_name() yields
    -- the name (mirrors the real REMethodDefinition:get_declaring_type()).
    if declaring_full ~= "ABSENT" then
        local dname
        if declaring_full == nil then
            dname = Mock.PINNED_DECLARING_TYPE_DEFAULT
        elseif declaring_full == "NIL" then
            dname = nil
        else
            dname = declaring_full
        end
        local dtd = dname ~= nil and Mock.simple_type(dname) or nil
        function m:get_declaring_type() return dtd end
    end

    return m
end

-- A hookable method whose get_name() is UNREADABLE (returns nil), simulating a
-- build/overload whose metadata name cannot be read. Everything else mirrors a
-- valid non-static method. Used to prove the gate refuses when an unknown-named
-- overload sits alongside a single readable `acquireItems`: the unknown could be
-- the same name, so uniqueness is not provable and the gate must fail closed.
function Mock.hookable_method_noname(is_static, param_type_names, return_type_name)
    local m = Mock.hookable_method("__placeholder__", is_static,
        param_type_names, return_type_name)
    function m:get_name() return nil end     -- name UNREADABLE
    return m
end

-- A hookable method whose get_num_params() returns an ARBITRARY `count` value
-- (possibly inconsistent with the actual param_type_names list, or non-integer/
-- negative/over-cap), so the metadata gate's arity validation can be exercised:
--   * count > 8            -> param_count_invalid (over the fully-verifiable cap)
--   * negative / fractional-> param_count_invalid
--   * count > #types       -> param_type_unknown (incomplete parameter metadata)
-- param_type_names builds the get_param_types() list exactly as hookable_method.
function Mock.hookable_method_count(is_static, count, param_type_names, return_type_name)
    local m = Mock.hookable_method("acquireItems", is_static,
        param_type_names, return_type_name)
    function m:get_num_params() return count end
    return m
end

-- A type definition exposing get_methods() for the gate's bounded walk. `methods`
-- is a Lua array of Mock.hookable_method(...). Optional get_full_name via
-- `full_name`. If `methods` is nil, get_methods() is ABSENT (unreadable).
function Mock.method_list_type(methods, full_name)
    local t = { __methods = methods }
    if methods ~= nil then
        function t:get_methods() return self.__methods end
    end
    if full_name ~= nil then
        function t:get_full_name() return full_name end
    end
    return t
end

-- --------------------------------------------------------------------------
-- method_locator fixtures (DOCUMENTED get_function + get_declaring_type).
--
-- These mirror the read-only REFramework metadata/pointer surface the
-- method_locator module uses: REMethodDefinition:get_name/is_static/
-- get_num_params/get_param_types/get_return_type/get_declaring_type/
-- get_function, plus sdk.to_int64 on the returned void*. get_function() returns
-- a plain Lua value standing in for a void*; the test's sdk.to_int64 maps it to
-- the integer address, so the module never depends on a real pointer userdata.
-- No address getter beyond get_function is exposed (the locator reads only that
-- documented pointer and never get_address/get_offset_from_base).
-- --------------------------------------------------------------------------

-- A locatable REMethodDefinition. Extends hookable_method with:
--   fn_value         : what get_function() returns (a stand-in void*). Pass nil
--                      to make get_function() return nil (pointer UNAVAILABLE);
--                      omit the whole arg (opts.fn_value == nil AND
--                      opts.no_get_function) to OMIT the getter entirely.
--   declaring_type   : the RETypeDefinition get_declaring_type() returns. Pass a
--                      Mock.method_list_type(nil, name)/typedef with get_full_name.
--                      nil + no_declaring omitted => getter present returning nil.
-- opts fields:
--   name (default "acquireItems"), is_static (default false),
--   param_type_names (default {"System.UInt32"}), return_type_name
--   (default "System.Void"), fn_value, declaring_type, no_get_function (bool),
--   no_declaring (bool).
function Mock.locatable_method(opts)
    opts = opts or {}
    local m = Mock.hookable_method(
        opts.name or "acquireItems",
        opts.is_static ~= nil and opts.is_static or false,
        opts.param_type_names or { "System.UInt32" },
        opts.return_type_name or "System.Void")
    if not opts.no_get_function then
        local fn = opts.fn_value
        function m:get_function() return fn end
    end
    if not opts.no_declaring then
        local dt = opts.declaring_type
        function m:get_declaring_type() return dt end
    end
    return m
end

-- --------------------------------------------------------------------------
-- type-LAYOUT fixtures (DOCUMENTED REField + RETypeDefinition hierarchy).
--
-- These mirror the read-only metadata surface the method_locator's OPTIONAL
-- layout block uses: RETypeDefinition:get_fields()/get_parent_type(), and
-- REField:get_name()/get_type()/get_declaring_type()/get_offset_from_base()/
-- is_static(). None exposes get_data or any value accessor -- the block reads
-- declared layout only, never a field VALUE. Verified against the pinned
-- REFramework source (commit d4611aef1d63effd3a736bdf9404ea702428017d):
-- get_offset_from_base() is a uint32 (0 is a real offset), is_static() a bool.
-- --------------------------------------------------------------------------

-- An REField-like layout record. opts:
--   name            : get_name() string (omit => getter present returning nil,
--                     simulating an unreadable name).
--   type_name       : get_type():get_full_name() (the declared type). nil =>
--                     get_type() present but returns a typedef with no full name
--                     (type UNKNOWN); pass no_type=true to OMIT get_type entirely.
--   declaring_name  : get_declaring_type():get_full_name(). nil + no_declaring
--                     omitted => get_declaring_type present returning nil. Pass
--                     no_declaring=true to OMIT the getter (declaring UNKNOWN).
--   offset          : get_offset_from_base() value. A NUMBER (incl. 0) is
--                     returned as-is; omit (nil) + no_offset not set => getter
--                     present returning nil (offset UNKNOWN); pass no_offset=true
--                     to OMIT the getter entirely. Pass a non-number to drive the
--                     "offset unreadable" guard.
--   is_static       : is_static() boolean; omit => getter ABSENT (static UNKNOWN).
function Mock.layout_field(opts)
    opts = opts or {}
    local f = {}
    function f:get_name() return opts.name end  -- nil => unreadable name
    if not opts.no_type then
        local td = Mock.simple_type(opts.type_name)  -- get_full_name -> type_name
        function f:get_type() return td end
    end
    if not opts.no_declaring then
        local dt = opts.declaring_name ~= nil
            and Mock.simple_type(opts.declaring_name) or nil
        function f:get_declaring_type() return dt end
    end
    if not opts.no_offset then
        local off = opts.offset
        function f:get_offset_from_base() return off end
    end
    if opts.is_static ~= nil then
        function f:is_static() return opts.is_static end
    end
    return f
end

-- A RETypeDefinition exposing the LAYOUT surface AND (optionally) the locate
-- surface, so ONE type can both resolve the method and report its field layout.
-- opts:
--   full_name   : get_full_name() string (nil => getter absent).
--   fields      : Lua array of Mock.layout_field(...). nil => get_fields() ABSENT
--                 (unreadable); pass raise_fields=true to make get_fields() RAISE.
--   parent      : another Mock.layout_type (or simple type) returned by
--                 get_parent_type(). nil + no_parent omitted => get_parent_type
--                 present returning nil (top of chain). Pass no_parent=true to
--                 OMIT the getter entirely (treated as top of chain).
--   methods     : Lua array of Mock.locatable_method(...) for get_methods()
--                 (so the same type drives find_unique_method). nil => get_methods
--                 ABSENT.
function Mock.layout_type(opts)
    opts = opts or {}
    local t = {}
    if opts.full_name ~= nil then
        function t:get_full_name() return opts.full_name end
    end
    if opts.raise_fields then
        function t:get_fields() error("get_fields raised") end
    elseif opts.fields ~= nil then
        function t:get_fields() return opts.fields end
    end
    if not opts.no_parent then
        local p = opts.parent
        function t:get_parent_type() return p end
    end
    if opts.methods ~= nil then
        function t:get_methods() return opts.methods end
    end
    -- get_field(name): look the named field up in the SAME `fields` list
    -- get_fields() exposes (so reflect.field_layout_meta -- used by the
    -- acquire_probe restricted-trial attestation cross-check -- resolves the
    -- source-backed handle field by name). Installed only when `fields` is
    -- present; absent otherwise (so a build with no readable fields -> field
    -- UNKNOWN). A Mock.layout_field's get_name() returns its own name.
    if opts.fields ~= nil and not opts.raise_fields then
        function t:get_field(name)
            for _, f in ipairs(opts.fields) do
                local ok, nm = pcall(function() return f:get_name() end)
                if ok and nm == name then return f end
            end
            return nil
        end
    end
    return t
end

-- A managed "container" object for the hook: get_type_definition() returns a
-- type whose get_full_name() == `runtime_type_name`, and the SOURCE-BACKED field
-- chain _ContainerHandle._Item._ItemID resolves to a BOXED `item_id` (so the
-- boxed-int path is exercised, never an address). The LEAF field is _ItemID --
-- the measured System.UInt32 instance field (see item_layout.json) -- NOT the
-- old C#-property-style guess "ItemID"; this mock deliberately exposes ONLY
-- _ItemID so a probe that still reads the old "ItemID" name sees UNKNOWN (the
-- tests reject the old-only name).
--
--   * item_id a NUMBER (incl. 0) => _ItemID is a boxed number with that value
--     (the clean-read, valid-UInt32 path; 0 is a real value, never UNKNOWN);
--   * item_id == nil             => the _Item object carries NO _ItemID field, so
--     the leaf reads nil ("leaf_unavailable" -- UNKNOWN, never 0);
--   * address_str backs tostring so a test can prove the code never uses it as id.
--
-- OPTIONAL `opts` (a table) models the per-STAGE failure cases for the field-read
-- diagnostic WITHOUT guessing any address:
--   * opts.no_handle = true  => _ContainerHandle is absent (nil) on the container
--     ("handle_unavailable");
--   * opts.no_item   = true  => _Item is absent (nil) on the handle
--     ("item_unavailable");
--   * opts.leaf_raw          => set _ItemID to this EXACT raw value (a malformed
--     leaf, e.g. a plain Mock.object() with no m_value, or a string) so the leaf
--     is PRESENT but not a boxed number ("leaf_conversion_invalid"). Takes
--     precedence over item_id. Use Mock.boxed(n) here to supply a normal value.
--   * opts.old_leaf = true   => the _Item object exposes ONLY the OLD, incorrect
--     "ItemID" name (boxed `item_id`) and NO _ItemID field. Proves a probe that
--     reads the corrected _ItemID leaf gets UNKNOWN on a build that only has the
--     old name -- i.e. the test rejects the old-only field.
function Mock.container(runtime_type_name, item_id, address_str, opts)
    opts = opts or {}
    local item_fields = {}
    if opts.old_leaf then
        -- ONLY the old, wrong name is present (no _ItemID).
        if item_id ~= nil then item_fields.ItemID = Mock.boxed(item_id) end
    elseif opts.leaf_raw ~= nil then
        item_fields._ItemID = opts.leaf_raw           -- malformed/explicit raw leaf
    elseif item_id ~= nil then
        item_fields._ItemID = Mock.boxed(item_id)      -- boxed System.UInt32 value
    end
    local item = Mock.object(item_fields)
    -- Build the handle's fields, omitting _Item entirely when no_item (a Lua table
    -- with the key UNSET, so get_field returns nil -- "item_unavailable"). Note a
    -- `(cond and nil) or x` idiom does NOT work here (it collapses to x), so set
    -- the key conditionally instead.
    local handle_fields = {}
    if not opts.no_item then handle_fields._Item = item end
    local handle = Mock.object(handle_fields)
    local container_fields = {}
    if not opts.no_handle then container_fields._ContainerHandle = handle end
    local o = { __fields = container_fields }
    -- Optional position chain. When opts.position is supplied the container ALSO
    -- carries, as a plain field, the next object in the getter chain so the
    -- getter method definitions (Mock.pos_getter) resolve it via :call(this). The
    -- chain mirrors the measured via.Component -> GameObject -> Transform -> vec3:
    -- the container exposes __gameobject (a Mock.object), which exposes __transform,
    -- which exposes __vec3 (a Mock.vec3). opts.position fields:
    --   x,y,z            : the vec3 component values (default 0,0,0) -- numbers.
    --   go_type/tr_type/vec_type : runtime type names the next object reports from
    --     get_type_definition():get_full_name() (defaults via.GameObject /
    --     via.Transform / via.vec3). Pass a WRONG name to drive a *_type_mismatch.
    --     Pass the string "NIL" to make that object's type UNreadable (the chain
    --     then relies on the gate's proven declared return type and proceeds).
    --   no_go/no_tr/no_vec : omit that hop's object so the getter returns nil
    --     ("gameobject_unavailable" / "transform_unavailable" / "position_unavailable").
    --   vec_opts         : forwarded to Mock.vec3 (e.g. { bad_x = ... } for an
    --     unreadable/non-finite component).
    if opts.position ~= nil then
        local p = opts.position
        local vec = nil
        if not p.no_vec then
            vec = Mock.vec3(p.x or 0, p.y or 0, p.z or 0,
                p.vec_type, p.vec_opts)
        end
        local tr = nil
        if not p.no_tr then
            local tr_fields = {}
            if vec ~= nil then tr_fields.__vec3 = vec end
            tr = Mock.typed_object(tr_fields, p.tr_type or "via.Transform")
        end
        local go = nil
        if not p.no_go then
            local go_fields = {}
            if tr ~= nil then go_fields.__transform = tr end
            go = Mock.typed_object(go_fields, p.go_type or "via.GameObject")
        end
        if go ~= nil then container_fields.__gameobject = go end
    end
    function o:get_field(name) return self.__fields[name] end
    function o:get_type_definition() return Mock.simple_type(runtime_type_name) end
    local mt = getmetatable(o) or {}
    mt.__tostring = function() return address_str or "0xCAFEBABE" end
    return setmetatable(o, mt)
end

-- --------------------------------------------------------------------------
-- Optional position-capture fixtures (getter chain + via.vec3 value type).
--
-- These mirror the DOCUMENTED surface the acquire_probe position capture uses:
--   * the getter chain is invoked via REMethodDefinition:call(instance)
--     (reflect.call), so a Mock.pos_getter is BOTH introspectable (get_name /
--     is_static / get_num_params / get_param_types / get_return_type, for the
--     pre-registration gate) AND callable (:call(this) returns this's next hop);
--   * the returned via.vec3 is a sol Vector3f userdata read by DIRECT MEMBER
--     (vec.x/.y/.z), matching this pinned build: parse_data in Sdk.cpp special-
--     cases a via.vec3 return into a sol Vector3f whose components are plain
--     .x/.y/.z members. It exposes NO get_field (a probe that calls get_field
--     RAISES, the tripwire for the fix) and NO get_type_definition by default
--     (the real surface -> the probe's where-available type validation falls back
--     to the gate's proven declared return type); a runtime type can still be
--     configured for the mismatch test. NO get_native_field, NO read_float/raw
--     pointer, NO address/offset getter is exposed here -- mirroring that the
--     probe reads none.
-- --------------------------------------------------------------------------

-- A managed object with named fields that ALSO reports a runtime type name from
-- get_type_definition():get_full_name(). `type_name` == "NIL" makes the type
-- UNreadable (get_type_definition() returns nil) so the probe's where-available
-- validation must fall back to the gate's proven declared return type.
function Mock.typed_object(fields, type_name)
    local o = { __fields = fields or {} }
    function o:get_field(name) return self.__fields[name] end
    if type_name == "NIL" then
        function o:get_type_definition() return nil end
    else
        function o:get_type_definition() return Mock.simple_type(type_name) end
    end
    return o
end

-- A via.vec3-like SOL VECTOR3F: components are read as DIRECT MEMBERS (vec.x/.y/.z
-- -> plain Lua numbers), matching this pinned REFramework build, where parse_data
-- in Sdk.cpp converts a via.vec3 return into a sol Vector3f userdata with .x/.y/.z
-- members. Deliberately exposes NO get_field (unlike a ValueType): a probe that
-- still calls vec:get_field(...) indexes a nil and RAISES -- the tripwire proving
-- the probe reads direct members, not get_field. By DEFAULT it also exposes NO
-- get_type_definition (the real sol Vector3f surface), so the probe's
-- where-available type validation finds the type UNreadable and proceeds on the
-- gate's proven declared return type.
--
-- `type_name` tunes the runtime-type surface for the where-available validation:
--   * nil / omitted  => get_type_definition ABSENT (the real surface; type
--     UNreadable -> proceed on declared contract);
--   * "NIL"          => get_type_definition() present but returns nil (also
--     UNreadable);
--   * any other string => get_type_definition():get_full_name() returns it, so a
--     WRONG name drives the probe's position_type_mismatch refusal (mock-only, to
--     keep covering the existing known mismatched-runtime-type path).
-- The component values are DIRECT Lua numbers, so the probe's strict finite-Single
-- read takes them directly -- never a boxed unwrap, never an address. `opts` models
-- per-component failure WITHOUT any address:
--   * opts.bad_x/bad_y/bad_z = "NIL"   => that member reads nil ("component_unreadable");
--   * opts.bad_x/bad_y/bad_z = "RAISE" => indexing that member RAISES (a throwing
--     member access; reflect.safe swallows it -> nil -> "component_unreadable");
--   * opts.bad_x/bad_y/bad_z = <number/string/value> => that member is set to the
--     EXACT value given (e.g. 0/0 for NaN, math.huge for inf, a non-number string)
--     so the strict finite-Single read rejects it ("component_nonfinite").
-- A tostring is an address-like string so a test can prove the code never uses it.
function Mock.vec3(x, y, z, type_name, opts)
    opts = opts or {}
    -- Resolved component values (nil => absent member). "RAISE" keys are held out of
    -- the values table and served by the __index metamethod so the access throws.
    local vals = { x = x, y = y, z = z }
    local raise = {}
    for _, c in ipairs({ "x", "y", "z" }) do
        local bad = opts["bad_" .. c]
        if bad == "NIL" then
            vals[c] = nil
        elseif bad == "RAISE" then
            vals[c] = nil
            raise[c] = true
        elseif bad ~= nil then
            vals[c] = bad
        end
    end

    -- get_type_definition is installed ONLY when a type surface is requested; the
    -- default sol Vector3f exposes none.
    local get_td = nil
    if type_name == "NIL" then
        get_td = function() return nil end
    elseif type_name ~= nil then
        local td = Mock.simple_type(type_name)
        get_td = function() return td end
    end

    -- An empty-bodied table whose metamethods serve direct members. There is NO
    -- get_field key, so vec:get_field(...) raises (attempt to call a nil value).
    local o = {}
    local mt = {
        __index = function(_, k)
            if raise[k] then error("vec3 member access raised: " .. tostring(k)) end
            if k == "x" or k == "y" or k == "z" then return vals[k] end
            if k == "get_type_definition" then return get_td end  -- nil unless requested
            return nil
        end,
        __tostring = function() return "0xVEC3ADDR" end,
    }
    return setmetatable(o, mt)
end

-- A zero-arg instance getter METHOD DEFINITION for the position chain: both
-- introspectable (for the gate) and callable (for the fire-time read). Metadata:
-- get_name()=name, is_static()=false (unless is_static passed), get_num_params()=0,
-- get_param_types()={}, get_return_type():get_full_name()=return_type_name. Call:
-- :call(this) returns this:get_field(next_field) -- i.e. the next hop the chain
-- object carries as a field -- so the SAME object the hook passes drives the walk.
-- Overrides for the gate's negative paths:
--   * is_static = true           => the gate rejects it (not_instance);
--   * num_params (a number)      => override get_num_params (e.g. 1 => not_zero_arg);
--   * no_is_static = true        => OMIT is_static() (gate sees static_unknown);
--   * no_return = true           => OMIT get_return_type() (return_type_unknown);
--   * return_type_name = "NIL"   => get_return_type() returns a typedef with no
--     full name (return_type_unknown).
function Mock.pos_getter(name, return_type_name, next_field, opts)
    opts = opts or {}
    local m = { __name = name, __next = next_field }
    function m:get_name() return self.__name end
    function m:get_num_params() return opts.num_params or 0 end
    function m:get_param_types() return {} end
    if not opts.no_is_static then
        local st = opts.is_static
        if st == nil then st = false end
        function m:is_static() return st end
    end
    if not opts.no_return then
        if return_type_name == "NIL" then
            local rt = {}
            function rt:get_full_name() return nil end
            function m:get_return_type() return rt end
        else
            local rt = Mock.simple_type(return_type_name)
            function m:get_return_type() return rt end
        end
    end
    function m:call(this, ...)
        if this == nil then return nil end
        local ok, v = pcall(function() return this:get_field(self.__next) end)
        if ok then return v end
        return nil
    end
    return m
end

-- Register the three position getter TYPES (via.Component / via.GameObject /
-- via.Transform) and the via.vec3 layout type into a registry.types map so the
-- acquire_probe position gate (reflect.td + find_unique_method +
-- field_layout_meta) resolves the full chain. `o` tunes the metadata for the
-- gate's negative paths WITHOUT touching the happy path:
--   * component_methods / gameobject_methods / transform_methods : REPLACE that
--     type's get_methods() list entirely (e.g. {} for no_match, or two getters
--     for ambiguous). Default = a single correct Mock.pos_getter.
--   * no_component / no_gameobject / no_transform / no_vec3 : OMIT that type so
--     reflect.td returns nil (type_unresolved).
--   * getter_go / getter_tr / getter_pos : REPLACE the single default getter for
--     that type with a custom Mock.pos_getter (for static/zero-arg/return paths).
--   * vec3_fields : REPLACE the via.vec3 layout field list (array of
--     Mock.layout_field) -- e.g. a non-Single x, a missing field, a static field.
-- The getter method definitions registered here are the SAME objects the gate
-- resolves and the hook later calls, so :call(this) walks the chain at fire time.
function Mock.register_position_types(registry, o)
    o = o or {}
    registry.types = registry.types or {}

    if not o.no_component then
        local methods = o.component_methods
        if methods == nil then
            methods = { o.getter_go
                or Mock.pos_getter("get_GameObject", "via.GameObject", "__gameobject") }
        end
        registry.types["via.Component"] = Mock.method_list_type(methods, "via.Component")
    end
    if not o.no_gameobject then
        local methods = o.gameobject_methods
        if methods == nil then
            methods = { o.getter_tr
                or Mock.pos_getter("get_Transform", "via.Transform", "__transform") }
        end
        registry.types["via.GameObject"] = Mock.method_list_type(methods, "via.GameObject")
    end
    if not o.no_transform then
        local methods = o.transform_methods
        if methods == nil then
            methods = { o.getter_pos
                or Mock.pos_getter("get_Position", "via.vec3", "__vec3") }
        end
        registry.types["via.Transform"] = Mock.method_list_type(methods, "via.Transform")
    end
    if not o.no_vec3 then
        local fields = o.vec3_fields
        if fields == nil then
            fields = {
                Mock.layout_field({ name = "x", type_name = "System.Single",
                    declaring_name = "via.vec3", offset = 16, is_static = false }),
                Mock.layout_field({ name = "y", type_name = "System.Single",
                    declaring_name = "via.vec3", offset = 20, is_static = false }),
                Mock.layout_field({ name = "z", type_name = "System.Single",
                    declaring_name = "via.vec3", offset = 24, is_static = false }),
            }
        end
        registry.types["via.vec3"] = Mock.layout_type({
            full_name = "via.vec3", fields = fields, no_parent = true })
    end
    return registry
end

-- The hook harness: a table a test holds to drive invocations. install() wires
-- sdk.hook/sdk.PreHookResult/sdk.to_managed_object and thread.get_hook_storage
-- to it. Pointers are plain Lua numbers/strings; `ptr_map` maps a pointer to the
-- managed object sdk.to_managed_object should return (nil => conversion fails;
-- the sentinel Mock.HOOK_RAISE as the mapped value => conversion RAISES).
function Mock.hook_harness()
    local H = {
        registered = {},          -- list of {method, pre, post}
        ptr_map = {},             -- ptr -> managed object | Mock.HOOK_RAISE
        _storage_stack = {},      -- per-invocation hook storage (LIFO)
        hook_calls = 0,
    }

    -- Map a pointer to the object to of sdk.to_managed_object(ptr). Chainable.
    function H:map(ptr, obj) self.ptr_map[ptr] = obj; return self end

    -- Fire ONE invocation of the Nth registered hook (default 1):
    --   args  : the Lua args table (args[1]=thread ctx, args[2]=this ptr, ...)
    --   retval: the value the "original" returns, handed to post.
    -- Returns (pre_result, post_result): what pre returned (should be
    -- CALL_ORIGINAL) and what post returned (should be retval, unchanged).
    -- Models the real lifecycle: a fresh hook storage is PUSHED before pre and
    -- POPPED after post (so nested fires each get isolated storage).
    function H:fire(args, retval, which)
        which = which or 1
        local reg = self.registered[which]
        if reg == nil then error("no hook #" .. tostring(which) .. " registered") end
        table.insert(self._storage_stack, {})          -- push per-invocation storage
        local pre_result = reg.pre(args)
        local post_result = reg.post(retval)
        table.remove(self._storage_stack)               -- pop/destroy at end of post
        return pre_result, post_result
    end

    -- Fire with a NESTED inner invocation happening between the outer pre and
    -- outer post, to prove storage isolation (reentrancy). `inner` is a function
    -- called with the harness while the outer invocation's storage is live; it
    -- typically calls H:fire(...) again. Returns the outer (pre, post) results.
    function H:fire_nested(args, retval, inner, which)
        which = which or 1
        local reg = self.registered[which]
        if reg == nil then error("no hook #" .. tostring(which) .. " registered") end
        table.insert(self._storage_stack, {})
        local pre_result = reg.pre(args)
        if inner ~= nil then inner(self) end             -- nested call(s) here
        local post_result = reg.post(retval)
        table.remove(self._storage_stack)
        return pre_result, post_result
    end

    return H
end

-- Sentinel: map a pointer to this so sdk.to_managed_object raises for it.
Mock.HOOK_RAISE = setmetatable({}, { __tostring = function() return "HOOK_RAISE" end })

-- --------------------------------------------------------------------------
-- Global environment installation
-- --------------------------------------------------------------------------

-- registry: { types = {name=typedef}, singletons = {name=object} }
function Mock.install(registry)
    registry = registry or { types = {}, singletons = {} }

    -- Optional hook harness (Mock.hook_harness()). When a test supplies one via
    -- registry.hook, sdk.hook/to_managed_object and thread.get_hook_storage route
    -- through it so the test can fire scripted invocations. When absent, inert
    -- but present defaults are installed so the entry point still loads/runs.
    local H = registry.hook

    _G.sdk = {
        find_type_definition = function(name) return registry.types[name] end,
        get_managed_singleton = function(name) return registry.singletons[name] end,
        -- to_int64: pass a NUMBER straight through (so a get_function() stand-in
        -- pointer -- a plain number here -- converts to that integer, exactly as
        -- the method_locator suite's own override does), nil otherwise. This is
        -- the documented void*->int64 path the acquire_probe's restricted-trial
        -- gate uses for its LIVE code-pointer read. It is NOT used on managed
        -- objects in these tests: reflect.to_int checks get_type_definition first
        -- and never reaches to_int64 for a boxed/managed value, so the ItemID/
        -- boxed-int paths are unaffected.
        to_int64 = function(p) if type(p) == "number" then return p end return nil end,
        create_managed_array = function() return nil end,
        -- Documented hook result codes. CALL_ORIGINAL/SKIP_ORIGINAL are distinct
        -- sentinels so a test can assert the pre callback returned CALL_ORIGINAL
        -- (and never SKIP_ORIGINAL).
        PreHookResult = {
            CALL_ORIGINAL = "CALL_ORIGINAL",
            SKIP_ORIGINAL = "SKIP_ORIGINAL",
        },
        -- Register a hook: record (method, pre, post) on the harness. Returns a
        -- truthy handle, mirroring the real sdk.hook's successful return.
        hook = function(method, pre, post)
            if H == nil then return true end     -- inert default: accept, do nothing
            H.hook_calls = H.hook_calls + 1
            H.registered[#H.registered + 1] = { method = method, pre = pre, post = post }
            return true
        end,
        -- Convert an args pointer to its managed object via the harness ptr_map.
        -- An unmapped pointer yields nil (conversion failed); the HOOK_RAISE
        -- sentinel makes the conversion RAISE (to exercise the pcall guard).
        to_managed_object = function(ptr)
            if H == nil then return nil end
            local v = H.ptr_map[ptr]
            if v == Mock.HOOK_RAISE then error("to_managed_object raised") end
            return v
        end,
    }

    -- thread.get_hook_storage returns the TOP of the harness's per-invocation
    -- storage stack (the storage for the innermost live invocation), matching the
    -- documented "ephemeral, popped at end of post, safe under recursion". With
    -- no harness, a single shared table is returned (adequate for load-only use).
    local _solo_storage = {}
    _G.thread = {
        get_hook_storage = function()
            if H == nil then return _solo_storage end
            local n = #H._storage_stack
            if n == 0 then return {} end
            return H._storage_stack[n]
        end,
        get_id = function() return 1 end,
        get_hash = function() return 1 end,
    }

    _G.log = {
        info = function() end,
        warn = function() end,
        error = function() end,
        debug = function() end,
    }

    -- re / imgui present but inert; the observer/entry modules only *register*
    -- callbacks at load, they do not require these to fire for logic tests.
    local noop = function() end
    _G.re = {
        on_frame = function() end,
        on_draw_ui = function() end,
        on_script_reset = function() end,
    }
    _G.imgui = setmetatable({}, { __index = function() return noop end })

    -- json.load_string only; the modules use their own ASCII encoder for output.
    _G.json = {
        load_string = function(_) return nil end,
        dump_string = function(_) return "" end,
    }

    return registry
end

return Mock
