-- Read paths for the game state the observer reports: world readiness, scene
-- hashes, inventory and stage collectibles. Data goes in and out as plain
-- Lua values. Every engine access fails closed and no game state is written.
--
-- Functions that can fail take an optional note(tag) callback and call it once
-- per failed read, so the caller can count errors.

local reflect = require("pragmata_ap.reflect")

local M = {}

local SCENE_MANAGER = "app.EnvironmentSceneManager"
local INVENTORY_MANAGER = "app.InventoryManager"
local GUI_MANAGER = "app.GuiManager"
local MAP_MANAGER = "app.MapDataManager"

local GOT_SIGNATURE = "isGotStageItem(System.Guid,System.UInt32)"
local GOT_NAME = "isGotStageItem"
local GOT_PARAM_TYPES = { "System.Guid", "System.UInt32" }

local RETRY_SECONDS = 5
local UNREADABLE_ENTRY_LIMIT = 8
local ITEM_BUDGET = 4096

local function ignore() end

-- Method cache ----------------------------------------------------------------

local methods_by_key = {}
local retry_after = {}

local function now()
    local t = reflect.safe(function() return os.clock() end)
    if type(t) == "number" then return t end
    return 0
end

local function retry_due(key)
    local at = retry_after[key]
    return at == nil or now() >= at
end

local function delay_retry(key)
    retry_after[key] = now() + RETRY_SECONDS
end

-- Finds a method by type name and exact signature. A found method is kept for
-- the session; a failed lookup is retried every few seconds.
function M.cached_method(type_name, signature)
    local key = type_name .. "|" .. signature
    local known = methods_by_key[key]
    if known ~= nil then return known end
    if not retry_due(key) then return nil end
    local type_def = reflect.td(type_name)
    if type_def == nil then return nil end
    local method = reflect.method(type_def, signature)
    if method == nil then
        delay_retry(key)
        return nil
    end
    methods_by_key[key] = method
    return method
end

local function first_field(obj, ...)
    for _, name in ipairs({ ... }) do
        local value = reflect.field(obj, name)
        if value ~= nil then return value end
    end
    return nil
end

-- World readiness ---------------------------------------------------------------

-- True or false when the scene manager says whether the world is loaded, nil
-- when it cannot be told. Tries the interface getter, the plain getter, then
-- the backing field.
function M.world_loaded()
    local manager = reflect.singleton(SCENE_MANAGER)
    if manager == nil then return nil end
    local getter = M.cached_method(SCENE_MANAGER, "app.ISystemLoadingElement.get_IsLoaded()")
    local answers = {
        function() return reflect.call(getter, manager) end,
        function() return manager:call("get_IsLoaded") end,
        function() return reflect.field(manager, "_IsLoaded") end,
    }
    for _, read in ipairs(answers) do
        local answer = reflect.safe(read)
        if type(answer) == "boolean" then return answer end
    end
    return nil
end

-- Scene hashes ------------------------------------------------------------------

-- One hash set from a getter method, falling back to a backing field. Returns
-- a sorted array (with the truncated/incomplete markers of the read) or nil.
local function read_hash_set(manager, signature, field_name)
    local getter = M.cached_method(SCENE_MANAGER, signature)
    local raw = reflect.call(getter, manager)
    if raw == nil then raw = reflect.field(manager, field_name) end
    if raw == nil then return nil end
    local hashes = reflect.numbers(raw)
    table.sort(hashes)
    return hashes
end

-- Returns the sorted current and destination scene hash arrays; either is nil
-- when unreadable. Both are nil when the scene manager is missing.
function M.scene_hashes()
    local manager = reflect.singleton(SCENE_MANAGER)
    if manager == nil then return nil, nil end
    local current = read_hash_set(manager, "getCurrentSceneIDHashes()", "_CurrentSceneID")
    local destination = read_hash_set(manager, "getDestSceneIDHashes()", "_DestSceneID")
    return current, destination
end

-- True when either hash array was only partly read.
function M.hashes_partial(current, destination)
    for _, hashes in ipairs({ current or {}, destination or {} }) do
        if hashes.incomplete or hashes.truncated then return true end
    end
    return false
end

local function same_list(a, b)
    if #a ~= #b then return false end
    for i = 1, #a do
        if a[i] ~= b[i] then return false end
    end
    return true
end

-- Whether a scene change is under way: true when the destination differs from
-- the current set, false when it is empty or equal, nil when it cannot be told.
function M.is_transitioning(current, destination)
    if destination == nil then return nil end
    if destination.incomplete or (current ~= nil and current.incomplete) then return nil end
    if #destination == 0 then return false end
    if current == nil then return nil end
    return not same_list(current, destination)
end

-- A single integer that changes when the scene changes. One hash is returned
-- as it is; several are folded in order into 0..2^31-1. Nil for an empty set.
function M.scene_id(hashes)
    if hashes == nil or #hashes == 0 then return nil end
    if #hashes == 1 then return hashes[1] end
    local id = 17
    for _, hash in ipairs(hashes) do
        id = (id * 31 + hash) % 2147483648
    end
    return id
end

-- Inventory ---------------------------------------------------------------------

local function read_resource(manager, quantity_getter, id)
    local quantity = reflect.to_int(reflect.call(quantity_getter, manager, id))
    return {
        id = id,
        quantity = quantity,
        known = quantity ~= nil,
        __order = { "id", "quantity", "known" },
    }
end

local function by_id(a, b) return a.id < b.id end

-- Reads the resource ids and their quantities. Returns
-- { known, truncated, resources } with resources sorted by id; an unreadable
-- quantity is nil, never 0.
function M.read_inventory(note)
    note = note or ignore
    local inventory = { known = false, truncated = false, resources = {} }

    local manager = reflect.singleton(INVENTORY_MANAGER)
    if manager == nil then
        note("inventory_manager_missing")
        return inventory
    end
    local ids_getter = M.cached_method(INVENTORY_MANAGER, "getItemIDs()")
    if ids_getter == nil then
        note("inventory_ids_method_missing")
        return inventory
    end
    local raw_ids = reflect.call(ids_getter, manager)
    if raw_ids == nil then
        note("inventory_ids_unreadable")
        return inventory
    end

    inventory.known = true
    local ids = reflect.numbers(raw_ids)
    if ids.incomplete or ids.truncated then
        inventory.truncated = true
        note("inventory_ids_partial")
    end

    local quantity_getter = M.cached_method(INVENTORY_MANAGER, "getItemQuantity(System.UInt32)")
    for _, id in ipairs(ids) do
        inventory.resources[#inventory.resources + 1] = read_resource(manager, quantity_getter, id)
    end
    table.sort(inventory.resources, by_id)
    return inventory
end

-- Collectibles ------------------------------------------------------------------

local OVERLOAD_RETRY_KEY = "got-overload"

-- The method that tells whether a stage item was collected: the exact
-- signature first, else the unique overload by name and parameter types.
-- Returns nil (and notes why) when neither works.
local function find_got_method(note)
    local method = M.cached_method(MAP_MANAGER, GOT_SIGNATURE)
    if method ~= nil then return method end

    if retry_due(OVERLOAD_RETRY_KEY) then
        local resolved, status = reflect.resolve_overload(
            reflect.td(MAP_MANAGER), GOT_NAME, GOT_PARAM_TYPES)
        if resolved ~= nil then
            methods_by_key[MAP_MANAGER .. "|" .. GOT_SIGNATURE] = resolved
            return resolved
        end
        delay_retry(OVERLOAD_RETRY_KEY)
        note("got_method_" .. tostring(status))
        return nil
    end
    note("got_method_unresolved")
    return nil
end

-- Cache of the per-item data that never changes while a Param lives: ids and
-- the rendered guid, keyed by native addresses. It holds numbers and strings
-- only and is dropped on a scene generation change, every CACHE_REFRESH-th call
-- and after any read that was not complete.
local CACHE_REFRESH = 5
local cache = nil
local call_count = 0

local function address_of(obj)
    local address = reflect.safe(function() return obj:get_address() end)
    if type(address) == "number" then return address end
    return nil
end

local function sort_key(item)
    return (item.guid or "") .. ":" .. tostring(item.stage_id) .. ":" .. tostring(item.item_id)
end

-- Reads an item. A cached record (found by Param address) replaces the id and
-- guid reads; the collected flag is always queried. Returns the item and the
-- record to cache for the next call. A record is marked complete only when
-- every part that exists was read, so a transient failure is never kept.
local function read_item(param, address, record, map_manager, get_got_method, note)
    local guid_object = reflect.field(param, "_ObjectId")
    if record ~= nil and (guid_object ~= nil) ~= record.has_guid then record = nil end

    local item_id, stage_id, guid
    if record ~= nil then
        item_id, stage_id, guid = record.item_id, record.stage_id, record.guid
        if record.guid_failed then note("collectible_guid_unreadable") end
    else
        item_id = reflect.to_int(reflect.field(param, "_ItemId"))
        stage_id = reflect.to_int(reflect.field(param, "_StageId"))
        if guid_object ~= nil then
            guid = reflect.guid_string(guid_object)
            if guid == nil then note("collectible_guid_unreadable") end
        end
        record = {
            address = address, item_id = item_id, stage_id = stage_id, guid = guid,
            has_guid = guid_object ~= nil, guid_failed = guid_object ~= nil and guid == nil,
            complete = item_id ~= nil and stage_id ~= nil and not (guid_object ~= nil and guid == nil),
        }
        record.key = sort_key(record)
    end

    local got = nil
    local got_method = (guid_object ~= nil and item_id ~= nil) and get_got_method() or nil
    if got_method ~= nil then
        local answer = reflect.call(got_method, map_manager, guid_object, item_id)
        if type(answer) == "boolean" then
            got = answer
        else
            note("collectible_got_unreadable")
        end
    end
    local item = {
        guid = guid,
        stage_id = stage_id,
        item_id = item_id,
        got = got,
        __order = { "guid", "stage_id", "item_id", "got" },
    }
    return item, record
end

-- Sorts by the text keys, which are built once per item.
local function sort_items(items, keys)
    table.sort(items, function(a, b) return keys[a] < keys[b] end)
end

-- The dictionary behind the stage items: its backing entry array and the
-- number of used slots, or nil when either cannot be read sensibly.
local function dictionary_entries(dictionary)
    local entries = first_field(dictionary, "_entries", "entries")
    local count = reflect.to_int(first_field(dictionary, "_count", "count"))
    if entries == nil or type(count) ~= "number" then return nil end
    if count < 0 or count > reflect.MAX_ELEMENTS then return nil end
    return entries, count
end

-- Calls visit(list) for each live dictionary entry's value list. Returns false
-- when a run of unreadable entries ended the walk early.
local function each_value_list(entries, count, visit)
    local misses = 0
    for i = 0, count - 1 do
        local entry = reflect.safe(function() return entries:get_element(i) end)
        if entry == nil then
            misses = misses + 1
            if misses >= UNREADABLE_ENTRY_LIMIT then return false end
        else
            misses = 0
            local hash_code = reflect.to_int(reflect.field(entry, "hashCode"))
            local freed = hash_code ~= nil and hash_code < 0
            local list = reflect.field(entry, "value")
            if freed or list == nil then
                -- nothing to visit in this slot
            elseif visit(list) == "stop" then
                return true
            end
        end
    end
    return true
end

local function read_stage_item_dictionary(note)
    local gui = reflect.singleton(GUI_MANAGER)
    if gui == nil then
        note("collectibles_gui_manager_missing")
        return nil
    end
    local map_getter = M.cached_method(GUI_MANAGER, "get_MapDataManager()")
    if map_getter == nil then
        note("collectibles_map_getter_missing")
        return nil
    end
    local map_manager = reflect.call(map_getter, gui)
    local dictionary = reflect.field(map_manager, "_StageItemDict")
    if dictionary == nil then
        note("collectibles_dictionary_missing")
        return nil
    end
    return map_manager, dictionary
end

-- Reads every stage item with its identity and collected flag. Returns
-- { known, truncated, incomplete, items }. The flag is true, false, or nil
-- when it cannot be read; it is queried again on every call. The generation
-- is any value that changes with the scene; a change drops the cache.
function M.read_collectibles(note, generation)
    note = note or ignore
    local result = { known = false, truncated = false, incomplete = false, items = {} }

    call_count = call_count + 1
    local old = cache
    cache = nil
    if call_count % CACHE_REFRESH == 0 or (old ~= nil and old.generation ~= generation) then
        old = nil
    end

    local map_manager, dictionary = read_stage_item_dictionary(note)
    if dictionary == nil then return result end
    local entries, count = dictionary_entries(dictionary)
    if entries == nil then
        note("collectibles_entries_unreadable")
        return result
    end
    if old ~= nil and old.count ~= count then old = nil end

    result.known = true
    local got_method, got_resolved = nil, false
    local function got_method_once()
        if not got_resolved then
            got_method, got_resolved = find_got_method(note), true
        end
        return got_method
    end
    local budget = reflect.new_budget(ITEM_BUDGET)
    local keys = {}
    local groups = {}

    local finished = each_value_list(entries, count, function(list)
        local params = reflect.elements(list, budget)
        local address = address_of(list)
        local old_group = old and old.groups[#groups + 1]
        if old_group ~= nil and (address == nil or old_group.address ~= address
                or old_group.size ~= #params) then
            old_group = nil
        end
        local group = { address = address, size = #params, records = {} }
        groups[#groups + 1] = group
        for i, param in ipairs(params) do
            local param_address = address_of(param)
            local record = old_group and old_group.records[i]
            if record ~= nil then
                local same_param = param_address ~= nil and record.address == param_address
                if not (record.complete and same_param) then record = nil end
            end
            local item
            item, group.records[i] = read_item(
                param, param_address, record, map_manager, got_method_once, note)
            result.items[#result.items + 1] = item
            keys[item] = group.records[i].key
        end
        if params.incomplete then
            result.incomplete = true
            note("collectibles_list_incomplete")
        end
        if params.truncated then
            result.truncated = true
            return "stop"
        end
    end)
    if not finished then
        result.incomplete = true
        note("collectibles_entries_incomplete")
    end

    if finished and not result.truncated and not result.incomplete then
        cache = { generation = generation, count = count, groups = groups }
    end
    sort_items(result.items, keys)
    return result
end

return M
