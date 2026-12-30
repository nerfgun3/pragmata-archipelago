-- item_delivery: the game-side half of AP item delivery. One session-long runner performs the native grants (items,
-- weapons, mods, perks) the bridge asks for, one request file and one response file per sequence. A small autorun stub
-- (written by launcher/install.py) loads this file at game start. Python counterpart: bridge/native_session_grant.py.
-- canonical_envelope.lua in the same folder is loaded with loadfile.
-- Safety: nothing native runs on load. GATE_ENABLED is false in the source (the launcher flips it in the installed
-- copy) and the native path is reachable only through process_request. A native call also needs a latched session
-- authorization, a per-request binding with a strictly increasing sequence, a fresh double readiness observation and
-- the verified call signature. An ambiguous call, a replay, a gap or a reused key halts the session; a response file
-- is never overwritten.

-- Readiness ("can receive items"): world loaded, player handle present, a stable scene id (read twice), save not busy,
-- inventory readable. No menu, pause or transition signal is available here. Training-sim guard (every kind, fail
-- closed; mirrors bridge/training_sim.py): the campaign sub-mode must be known and not 350128738, the scene not a sim
-- stage, and the inventory ids not the sandbox shape. Unknown means not ready: defer, no call.
-- attempt_key is a SHA-256 derivation made in Python; Lua only checks that it is a bounded string, unique in the
-- session and bound into the echoed request digest. Local file consistency is not authenticated consent.
local GUARD_KEY = "__PRAGMATA_AP_SESSION_GRANT_RUNNER_GUARD_V1__"

do
    local existing = rawget(_G, GUARD_KEY)
    if type(existing) == "table" then
        if existing.public ~= nil then
            return existing.public
        end
        return {
            reused = true, completed = false, refused = true,
            refuse_reason = "a prior session-grant-runner load in this Lua state did not "
                .. "complete; refusing to re-initialise (no same-state reset)",
            run = function() return { state = "refused" } end,
            poll = function() end,
        }
    end
end

local _guard = { completed = false, public = nil }
rawset(_G, GUARD_KEY, _guard)

-- Private gate, read only at the top of the native path.
local GATE_ENABLED = false

-- Paths are relative to reframework/data/.
local BOOTSTRAP_PATH = "pragmata_ap/session_grant_bootstrap.json"
local CHILD_PREFIX = "pragmata_ap/session_grant/"          -- + <nonce> + "/" + filename
local HELLO_FILENAME = "session_grant_hello.json"
local SESSION_AUTH_FILENAME = "session_grant_auth.json"
local REQUEST_PREFIX, REQUEST_SUFFIX = "req_", ".json"      -- req_<seq>.json
local RESPONSE_PREFIX, RESPONSE_SUFFIX = "resp_", ".json"   -- resp_<seq>.json

local SESSION_PURPOSE = "pragmata.direct_id_session_grant.v1"
local PROTOCOL_VERSION = 1
local REQUEST_ROLE = "direct_id_grant_request"
local RESPONSE_ROLE = "direct_id_grant_response"
local HELLO_KIND = "allocation_dry_run"
local HELLO_DRY_PROTOCOL_VERSION = 2
local HELLO_ROLE = "hello"

local MAX_FILE_BYTES = 64 * 1024
local READ_CHUNK = MAX_FILE_BYTES + 1
local NONCE_MIN_LEN, NONCE_MAX_LEN = 8, 128

-- Bounded session limits.
local POLL_HZ = 4.0
local POLL_PERIOD = 1.0 / POLL_HZ
-- default idle wait once latched, and the cap for idle_timeout_seconds (before latching only the hard ceiling applies)
local SESSION_MAX_SECONDS = 3600.0
local SESSION_HARD_MAX_SECONDS = 43200.0  -- absolute ceiling from first tick, lease or not (12 h)
local RENEWAL_POLL_SECONDS = 30.0         -- how often the latched session re-reads the auth file for a lease renewal
local RENEWAL_POLL_FAST_SECONDS = 5.0     -- ... while less than RENEWAL_FAST_WINDOW_SECONDS of lease remain
local RENEWAL_FAST_WINDOW_SECONDS = 60.0
local REQUEST_WAIT_SECONDS = SESSION_MAX_SECONDS  -- default idle wait; the authorization may set a smaller one
local READY_DEADLINE_SECONDS = 120.0   -- per-request: max wait for "ready" before a no-call refusal
local WEAPON_READY_DEADLINE_SECONDS = 300.0   -- weapon_acquire only (settle / UI-quiet gates may defer longer)
local STATUS_FILENAME = "session_status.json"
local READY_PHASE = 20                 -- mirrors bridge/snapshot_checks.REQUIRED_PHASE
local MAX_SEQUENCE_HARD = 1024         -- absolute ceiling regardless of the authorization
local SCAN_AHEAD = 4                   -- how far above the next sequence we look (gap detection)
local AUTH_MAX_WINDOW_SECONDS = 3600.0

local EXPECT_METHOD_NAME = "acquireInventoryItemMain"
local GRANT_METHOD_SIGNATURE =
    "acquireInventoryItemMain(System.UInt32, System.Int32, app.InventoryManager.AcquireItemOptions)"
local EXPECT_PARAM_TYPES = { "System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions" }
local EXPECT_RETURN_TYPE = "System.Void"
local EXPECT_STATIC = false

local T_INVENTORY = "app.InventoryManager"
local T_SCENE = "app.EnvironmentSceneManager"
local T_SAVE = "app.SaveDataManager"
local T_CHARACTER = "app.CharacterManager"
local SIG_GET_ITEM_IDS = "getItemIDs()"
local SIG_GET_ITEM_QTY = "getItemQuantity(System.UInt32)"
local SIG_SCENE_IS_LOADED = "get_IsLoaded"
local SIG_SAVE_IS_BUSY = "get_IsBusy"
local F_CACHED_PLAYER_HANDLE = "CachedPlayerHandle"
local EXPECT_PLAYER_HANDLE_TYPE = "app.PlayerHandle"
-- Training-sim signature (mirrors bridge/training_sim.py; see the limits in the header).
local SIM_SUB_MODE_HASH = 350128738
local SIM_SENTINEL_RESOURCE = 2870192522
local SIM_MAX_RESOURCES = 4
local SIM_SCENES = { [1130435072] = true, [2900392339] = true }
-- The Shelter (st13_100). Weapon requests there wait for a longer scene-stable time
-- (WEAPON_GATES.scene_stable_shelter); mirrors bridge/native_session_grant.SHELTER_SCENES.
local SHELTER_SCENES = { [3062156525] = true }

-- Loads canonical_envelope.lua (same folder as this file) with loadfile.
local function this_dir()
    if type(debug) ~= "table" or type(debug.getinfo) ~= "function" then return nil end
    local info = debug.getinfo(1, "S")
    if type(info) ~= "table" then return nil end
    local src = info.source
    if type(src) ~= "string" then return nil end
    if src:sub(1, 1) == "@" then src = src:sub(2) end
    return src:match("^(.*[/\\])[^/\\]+$")
end
local _DIR = this_dir()

local function load_canonical_envelope()
    if _DIR == nil then return nil, "runner directory unresolved" end
    local chunk, lerr = loadfile(_DIR .. "canonical_envelope.lua")
    if chunk == nil then return nil, "loadfile failed: " .. tostring(lerr) end
    local ok, mod = pcall(chunk)
    if not ok then return nil, "chunk raised: " .. tostring(mod) end
    if type(mod) ~= "table" then return nil, "canonical_envelope did not return a table" end
    return mod, nil
end
local canonical, canonical_err = load_canonical_envelope()

local function is_table(v) return type(v) == "table" end
local function is_function(v) return type(v) == "function" end
local function is_nonempty_string(v) return type(v) == "string" and #v > 0 end
local function is_finite_number(v)
    if type(v) ~= "number" then return false end
    if v ~= v then return false end
    if v == math.huge or v == -math.huge then return false end
    return true
end
-- Integer text for file names and JSON, portable across hosts.
local function fmt_int(v) return string.format("%.0f", math.floor(v)) end

-- ===========================================================================
-- Inline request validator: pure, no IO, no sdk. Mirrors bridge/native_grant_transport.py for the session purpose:
-- the key-binding purpose is SESSION_PURPOSE, the ack carries a purpose suffix, and the per-instance identity omits
-- attempt_key (it varies per request). Sequencing and the spent table live in the session state below.
-- ===========================================================================
local validator = nil
local _validator_build_error = nil
do
    if canonical == nil then
        _validator_build_error = "canonical envelope helper not loaded; validator unavailable"
    else
        local V = {}
        local DESC_SCHEME = "pragmata.grantdesc.v1"
        local KEYBIND_SCHEME = "pragmata.granttkey.v1"
        local REQID_SCHEME = "pragmata.granttreqid.v1"
        local ACK_SCHEME = "pragmata.granttack.v1"

        -- Legacy two-entry allowlist (data only).
        local DESCRIPTOR = {
            ap_item_id = 9900001, inventory_resource_id = 2227368435, quantity = 100,
            method_name = EXPECT_METHOD_NAME,
            method_param_types = { "System.UInt32", "System.Int32",
                                   "app.InventoryManager.AcquireItemOptions" },
            method_return_type = "System.Void", options_proposal = "nil", options_tested = false,
        }
        local COMPONENT_DESCRIPTOR = {}
        for k, v in pairs(DESCRIPTOR) do COMPONENT_DESCRIPTOR[k] = v end
        COMPONENT_DESCRIPTOR.ap_item_id = 9900002
        COMPONENT_DESCRIPTOR.inventory_resource_id = 187746965
        COMPONENT_DESCRIPTOR.quantity = 1
        -- Bounded family table {inventory_resource_id -> {family, max_qty}} (data; mirrors
        -- bridge/grant_descriptors.FAMILY_RESOURCE_TABLE). Non-legacy descriptors carry a self-describing
        -- ap_item_id = FAMILY_AP_BASE + resource*FAMILY_QTY_SPAN + quantity. The descriptor is derived from the id,
        -- never trusted, and then compared field by field.
        local FAMILY_RESOURCES = {
            [2227368435] = { "proven_resource", 2500 },     -- Lunafilament
            [187746965]  = { "proven_resource", 10 },       -- Upgrade Components
            [2107318115] = { "inventory_resource", 2 },     -- Pure Lunum
            [701076331]  = { "inventory_resource", 1 },     -- Cabin Coin
        }
        local KNOWN_FAMILIES = { proven = true, proven_resource = true, inventory_resource = true,
                                 key_item = true, perk_unlock = true, weapon = true, mod = true, capacity = true }
        V.KNOWN_FAMILIES = KNOWN_FAMILIES
        local FAMILY_AP_BASE, FAMILY_QTY_SPAN = 2 ^ 45, 4096
        -- Extended kinds (mirror bridge/native_session_grant.py). Self-describing ids:
        --   key item  = KEY_AP_BASE  + inventory id (quantity fixed 1; same native call as resources)
        --   perk      = PERK_AP_BASE + perk id      (EnhanceManager.unlockPerk(System.UInt32))
        --   weapon    = WEAPON_AP_BASE + weapon id (acquireItem(AcquisitionItemInfo, nil) for a gadget with a vacant
        -- slot, else WeaponManager.unlockWeapon only; see Weapon delivery)
        local KEY_AP_BASE, PERK_AP_BASE, WEAPON_AP_BASE, EXT_SPAN = 2 ^ 46, 2 ^ 47, 2 ^ 48, 2 ^ 32
        --   mod       = MOD_AP_BASE + mod perk id  (InventoryManager.acquirePerk(PerkItemInfo(629542793, perk, 1),
        -- nil))
        local MOD_AP_BASE = 2 ^ 49
        --   capacity  = CAPACITY_AP_BASE + SOURCE item id (InventoryManager.acquireInventoryItem(src, 1, nil) = Main +
        --               ItemConversion: +1 level of a capacity perk + a dst item; see Capacity items)
        local CAPACITY_AP_BASE = 2 ^ 50
        local CAPACITY_DESCRIPTOR = {
            method_name = "acquireInventoryItem",
            method_param_types = { "System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions" },
            method_return_type = "System.Void", options_proposal = "nil", options_tested = false,
        }
        -- source item id -> { perk = capacity perk id, dst = dst item id, dstn = dst quantity } (the game's
        -- ItemConversion rows; mirrors bridge/native_session_grant.CAPACITY_ITEMS). Data only.
        local CAPACITY_ITEMS = {
            -- Cartridge Holder (+ Repair Cartridge x1)
            [3940343410] = { perk = 1908354787, dst = 2870192522, dstn = 1 },
            [1931569026] = { perk = 1596387545, dst = 644722379, dstn = 0 },    -- Storage Expander (no dst item)
        }
        -- The 39 mod perk ids (28 first-get ids of family "mod" plus 11 Stamp Club cell rewards; item hash 629542793).
        local MODS = {
            [3734386231] = true, [4281630528] = true, [222351683] = true, [37602704] = true, [1938336626] = true,
            [2347484546] = true, [1682595396] = true, [1761034779] = true, [3859450247] = true, [4157252743] = true,
            [165076990] = true, [1950198017] = true, [1588745493] = true, [3857238058] = true, [2152001721] = true,
            [2117905163] = true, [3174905212] = true, [118750749] = true, [1230148579] = true, [2358530045] = true,
            [3421969443] = true, [1705037834] = true, [964231482] = true, [1142009978] = true, [733229435] = true,
            [2023588539] = true, [4140706821] = true, [2331413654] = true,
            -- The 11 Stamp Club cell reward mods (the reward item id is the mod perk id; same item hash 629542793
            -- and acquirePerk family).
            [203929731] = true, [4131381329] = true, [3141323042] = true, [3830507477] = true, [1860837313] = true,
            [3694508579] = true, [1079416751] = true, [1964482894] = true, [3957590275] = true, [2569583910] = true,
            [1565446360] = true,
        }
        local MOD_DESCRIPTOR = {
            method_name = "acquirePerk",
            method_param_types = { "app.PerkItemInfo", "app.InventoryManager.AcquireItemOptions" },
            method_return_type = "app.PerkItemInfo", options_proposal = "nil", options_tested = false,
        }
        -- 16 Earth Memories (the catalog build's Earth Memory gifts) + Red Gate Key. Data only.
        local KEY_ITEMS = {
            [1449550544] = true, [2817286685] = true, [2716541145] = true, [1591402201] = true,
            [3929263919] = true, [3084090558] = true, [60698712] = true, [1123299822] = true,
            [1966150077] = true, [1951767408] = true, [546576816] = true, [3440652198] = true,
            [3970737334] = true, [1650242729] = true, [3136906403] = true, [1010019990] = true,
            [2429803748] = true,   -- Red Gate Key
            [1942031930] = true, [3090659029] = true, [558265447] = true,   -- 6 Training Data (suppress mode)
            [3036423139] = true, [1887847758] = true, [3746788365] = true,
        }
        -- Story-critical: refused even if a request names them (Gen Chip, Shelter License Key).
        local STORY_CRITICAL = { [594303752] = true, [1802091743] = true, [3549133694] = true }
        -- Story abilities (4), ability_purchase perks (11) and hacking nodes (8). Story Scan 2481915581 is not
        -- allowlisted (contract: bridge/grant_mapping.PERK_IDS).
        local PERKS = {
            [3553535700] = true, [4251594225] = true, [3372994762] = true, [1908363473] = true,
            [1189307844] = true, [1379549660] = true, [690202999] = true, [2253119052] = true,
            [4133191251] = true, [1147259676] = true, [3345336964] = true, [2544407042] = true,
            [3575509088] = true, [3735227779] = true, [2960685315] = true,
            [155565408] = true, [3074270727] = true, [3889127890] = true, [1317660761] = true,
            [1585667794] = true, [4085891812] = true, [911942583] = true, [4063943238] = true,
        }
        local PERK_DESCRIPTOR = {
            method_name = "unlockPerk", method_param_types = { "System.UInt32" },
            method_return_type = "System.Void", options_proposal = "none", options_tested = false,
        }
        -- The 16 deliverable catalog weapons (items[].native.weapon_id): the 17 catalog weapons minus
        -- EXCLUDED_WEAPONS. Data only; mirrors bridge/native_session_grant.py WEAPON_ALLOWLIST / WEAPON_EXCLUDED.
        local WEAPONS = {
            [163051433] = true, [494541585] = true, [713657173] = true, [775612873] = true,
            [860467045] = true, [1028629837] = true, [1107688515] = true, [1504483110] = true,
            [2427932221] = true, [2600790876] = true, [2620883957] = true, [2629333698] = true,
            [3183340999] = true, [3320209826] = true, [3613536690] = true, [4281100518] = true,
        }
        -- Never delivered, whatever a request says (refused with this reason, no native call).
        local EXCLUDED_WEAPONS = {
            [3516715133] = "unresolved weapon (no GUI name; not known to be an obtainable weapon)",
        }
        local WEAPON_DESCRIPTOR = {
            method_name = "acquireWeaponItem",
            method_param_types = { "app.WeaponItemInfo", "System.Action`1<app.WeaponItemInfo>",
                "app.InventoryManager.AcquireItemOptions" },
            method_return_type = "System.Void", options_proposal = "nil", options_tested = false,
        }
        local function in_band(id, base)
            return type(id) == "number" and id == math.floor(id) and id >= base and id < base + EXT_SPAN
        end
        local function descriptor_for_item(id)
            if id == 9900001 then return DESCRIPTOR end
            if id == 9900002 then return COMPONENT_DESCRIPTOR end
            if in_band(id, CAPACITY_AP_BASE) then
                local cid = math.floor(id - CAPACITY_AP_BASE)
                if CAPACITY_ITEMS[cid] == nil or STORY_CRITICAL[cid] then return nil end
                local D = {}
                for k, v in pairs(CAPACITY_DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), cid, 1
                return D
            end
            if in_band(id, WEAPON_AP_BASE) then
                local wid = math.floor(id - WEAPON_AP_BASE)
                if WEAPONS[wid] ~= true then return nil end
                local D = {}
                for k, v in pairs(WEAPON_DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), wid, 1
                return D
            end
            if in_band(id, MOD_AP_BASE) then
                local mid = math.floor(id - MOD_AP_BASE)
                if MODS[mid] ~= true then return nil end
                local D = {}
                for k, v in pairs(MOD_DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), mid, 1
                return D
            end
            if in_band(id, PERK_AP_BASE) then
                local pid = math.floor(id - PERK_AP_BASE)
                if PERKS[pid] ~= true or STORY_CRITICAL[pid] then return nil end
                local D = {}
                for k, v in pairs(PERK_DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), pid, 1
                return D
            end
            if in_band(id, KEY_AP_BASE) then
                local iid = math.floor(id - KEY_AP_BASE)
                if KEY_ITEMS[iid] ~= true or STORY_CRITICAL[iid] then return nil end
                local D = {}
                for k, v in pairs(DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), iid, 1
                return D
            end
            if type(id) == "number" and id == math.floor(id) and id >= FAMILY_AP_BASE and id < KEY_AP_BASE then
                local off = id - FAMILY_AP_BASE
                local qty = off % FAMILY_QTY_SPAN
                local res = (off - qty) / FAMILY_QTY_SPAN
                local ent = FAMILY_RESOURCES[res]
                if ent == nil or qty < 1 or qty > ent[2] then return nil end
                local D = {}
                for k, v in pairs(DESCRIPTOR) do D[k] = v end
                D.ap_item_id, D.inventory_resource_id, D.quantity = math.floor(id), math.floor(res), math.floor(qty)
                return D
            end
            return nil
        end
        V.descriptor_for_item = descriptor_for_item
        -- Grant kind derived from the id band (kept out of the descriptor table).
        function V.kind_of(D)
            if D == nil then return nil end
            if in_band(D.ap_item_id, CAPACITY_AP_BASE) then return "capacity_item" end
            if in_band(D.ap_item_id, WEAPON_AP_BASE) then return "weapon_acquire" end
            if in_band(D.ap_item_id, MOD_AP_BASE) then return "mod_acquire" end
            if in_band(D.ap_item_id, PERK_AP_BASE) then return "perk_unlock" end
            if in_band(D.ap_item_id, KEY_AP_BASE) then return "inventory_key_item" end
            return "inventory_resource"
        end
        -- Family of a validated descriptor; kept out of the descriptor table so the strict unexpected-field check
        -- on request descriptors is unchanged.
        function V.family_of(D)
            if D == nil then return nil end
            if D.ap_item_id == 9900001 or D.ap_item_id == 9900002 then return "proven" end
            local kind = V.kind_of(D)
            if kind == "perk_unlock" then return "perk_unlock" end
            if kind == "inventory_key_item" then return "key_item" end
            if kind == "weapon_acquire" then return "weapon" end
            if kind == "mod_acquire" then return "mod" end
            if kind == "capacity_item" then return "capacity" end
            local ent = FAMILY_RESOURCES[D.inventory_resource_id]
            return ent and ent[1] or nil
        end
        -- Conversion row of a validated capacity descriptor: a { perk, dst, dstn } copy, or nil.
        function V.capacity_of(D)
            if D == nil or V.kind_of(D) ~= "capacity_item" then return nil end
            local c = CAPACITY_ITEMS[D.inventory_resource_id]
            if c == nil then return nil end
            return { perk = c.perk, dst = c.dst, dstn = c.dstn }
        end
        V.DESCRIPTOR = DESCRIPTOR

        local FIELD_MIN_LEN, FIELD_MAX_LEN, DESC_STR_MAX_LEN = 1, 4096, 1024
        local SEQ_MIN, SEQ_MAX = 1, 2 ^ 53
        local is_strict_integer = canonical.is_strict_integer

        local function is_bounded_string(v, maxlen)
            return type(v) == "string" and #v >= FIELD_MIN_LEN and #v <= (maxlen or FIELD_MAX_LEN)
        end
        local function is_sequence_int(v) return is_strict_integer(v) and v >= SEQ_MIN and v <= SEQ_MAX end
        local function is_nonneg_int(v) return is_strict_integer(v) and v >= 0 end
        local function framed(tag, value) return "|" .. tag .. "#" .. tostring(#value) .. ":" .. value end

        local function descriptor_segment(d)
            local D = d or DESCRIPTOR
            local parts = {
                DESC_SCHEME,
                "|ap=" .. tostring(D.ap_item_id),
                "|inv=" .. tostring(D.inventory_resource_id),
                "|qty=" .. tostring(D.quantity),
                framed("meth", D.method_name),
                "|nparams=" .. tostring(#D.method_param_types),
            }
            for _, pt in ipairs(D.method_param_types) do parts[#parts + 1] = framed("pt", pt) end
            parts[#parts + 1] = framed("ret", D.method_return_type)
            parts[#parts + 1] = framed("opt", D.options_proposal)
            parts[#parts + 1] = "|opttested=" .. (D.options_tested and "1" or "0")
            return table.concat(parts)
        end

        local function key_binding_payload(att, run, rid, tok, bld, d)
            return KEYBIND_SCHEME
                .. framed("purpose", SESSION_PURPOSE)
                .. "|desc=" .. descriptor_segment(d)
                .. framed("att", att) .. framed("run", run) .. framed("rid", rid)
                .. framed("tok", tok) .. framed("bld", bld)
        end
        local function canonical_reqid(att, run, rid, tok, bld, seq, d)
            return REQID_SCHEME .. "|pv=" .. tostring(PROTOCOL_VERSION)
                .. framed("role", REQUEST_ROLE)
                .. "|kb=" .. key_binding_payload(att, run, rid, tok, bld, d)
                .. "|seq=" .. tostring(seq)
        end
        local function canonical_ack(att, seq)
            return ACK_SCHEME .. "|k#" .. tostring(#att) .. ":" .. att .. "|seq=" .. tostring(seq)
                .. "|p#" .. tostring(#SESSION_PURPOSE) .. ":" .. SESSION_PURPOSE
        end
        V.canonical_ack = canonical_ack

        local function validate_descriptor(d)
            if type(d) ~= "table" then return false, "descriptor not an object" end
            if in_band(d.ap_item_id, WEAPON_AP_BASE) then
                local why = EXCLUDED_WEAPONS[math.floor(d.ap_item_id - WEAPON_AP_BASE)]
                if why ~= nil then return false, "weapon excluded from delivery: " .. why end
            end
            local D = descriptor_for_item(d.ap_item_id)
            if D == nil then return false, "unsupported descriptor.ap_item_id" end
            if not (is_strict_integer(d.inventory_resource_id) and d.inventory_resource_id == D.inventory_resource_id)
                then
                return false, "descriptor.inventory_resource_id mismatch"
            end
            if not (is_strict_integer(d.quantity) and d.quantity == D.quantity) then
                return false, "descriptor.quantity mismatch"
            end
            if not is_bounded_string(d.method_name, DESC_STR_MAX_LEN) or d.method_name ~= D.method_name then
                return false, "descriptor.method_name mismatch"
            end
            if not is_bounded_string(d.method_return_type, DESC_STR_MAX_LEN)
                    or d.method_return_type ~= D.method_return_type then
                return false, "descriptor.method_return_type mismatch"
            end
            local pts, want = d.method_param_types, D.method_param_types
            if type(pts) ~= "table" or #pts ~= #want then return false, "descriptor.method_param_types wrong shape" end
            local count = 0
            for k, _ in pairs(pts) do
                count = count + 1
                if type(k) ~= "number" then return false, "descriptor.method_param_types non-array key" end
            end
            if count ~= #want then return false, "descriptor.method_param_types has extra keys" end
            for i = 1, #want do
                if not is_bounded_string(pts[i], DESC_STR_MAX_LEN) or pts[i] ~= want[i] then
                    return false, "descriptor.method_param_types[" .. i .. "] mismatch"
                end
            end
            if not is_bounded_string(d.options_proposal, DESC_STR_MAX_LEN) or d.options_proposal ~= D.options_proposal
                then
                return false, "descriptor.options_proposal mismatch"
            end
            if d.options_tested ~= false then return false, "descriptor.options_tested must be strict false" end
            local allowed = {
                ap_item_id = true, inventory_resource_id = true, quantity = true, method_name = true,
                method_param_types = true, method_return_type = true, options_proposal = true,
                options_tested = true,
            }
            for k, _ in pairs(d) do
                if type(k) ~= "string" or not allowed[k] then return false, "descriptor has unexpected field" end
            end
            return true
        end
        V.validate_descriptor = validate_descriptor

        -- V.new(ident): ident = { run_token, runner_id, runner_token, build_id }.
        function V.new(hello)
            if type(hello) ~= "table" then return nil, "hello must be a table" end
            local IDENT = { "run_token", "runner_id", "runner_token", "build_id" }
            local ident = {}
            for _, f in ipairs(IDENT) do
                if not is_bounded_string(hello[f]) then
                    return nil, "hello." .. f .. " must be a non-empty bounded string"
                end
                ident[f] = hello[f]
            end
            local self = {}
            -- Pure: returns (ok, reason, stage, reqid, sequence, native_requested, delivery, attempt_key)
            function self.validate_record(record)
                if type(record) ~= "table" then return false, "record is not a table", "shape" end
                if not is_strict_integer(record.protocol_version) then
                    return false, "protocol_version missing or not a strict integer", "version"
                end
                if record.protocol_version ~= PROTOCOL_VERSION then return false, "protocol_version mismatch",
                    "version" end
                if record.purpose ~= SESSION_PURPOSE then
                    return false, "purpose is not the session-grant purpose; refusing", "purpose"
                end
                if record.role ~= REQUEST_ROLE then return false, "role is not the request role; refusing", "role" end
                if record.native_performed == nil then
                    return false, "native_performed missing (must be present and false)", "performed"
                end
                if record.native_performed ~= false then
                    return false, "request claims a native action performed; refusing", "performed"
                end
                if type(record.native_requested) ~= "boolean" then
                    return false, "native_requested must be a strict boolean", "native_requested"
                end
                if not is_sequence_int(record.sequence) then
                    return false, "sequence must be a bounded strict integer", "sequence"
                end
                if not is_nonneg_int(record.grant_delivery_id) then
                    return false, "grant_delivery_id must be a non-negative strict integer", "delivery"
                end
                if not is_bounded_string(record.attempt_key) then
                    return false, "attempt_key must be a non-empty bounded string", "identity", nil, record.sequence
                end
                local vals = {}
                for _, f in ipairs(IDENT) do
                    if not is_bounded_string(record[f]) then
                        return false, f .. " must be a non-empty bounded string", "identity", nil, record.sequence
                    end
                    vals[f] = record[f]
                end
                local dok, derr = validate_descriptor(record.descriptor)
                if not dok then
                    local bad = canonical_reqid(record.attempt_key, vals.run_token, vals.runner_id,
                        vals.runner_token, vals.build_id, record.sequence)
                    return false, "descriptor mismatch: " .. tostring(derr), "descriptor", bad,
                        record.sequence, record.native_requested, record.grant_delivery_id
                end
                local reqid = canonical_reqid(record.attempt_key, vals.run_token, vals.runner_id,
                    vals.runner_token, vals.build_id, record.sequence,
                    descriptor_for_item(record.descriptor.ap_item_id))
                for _, f in ipairs(IDENT) do
                    if vals[f] ~= ident[f] then
                        return false, f .. " does not match this runner instance", "identity", reqid,
                            record.sequence, record.native_requested, record.grant_delivery_id
                    end
                end
                return true, nil, "accept", reqid, record.sequence, record.native_requested,
                    record.grant_delivery_id, record.attempt_key
            end
            return self
        end
        validator = V
    end
end
local _bundle_error = canonical_err or _validator_build_error

-- ===========================================================================
-- Read-only reflection helpers.
-- ===========================================================================
local function safe(fn)
    local ok, v = pcall(fn)
    if ok then return v end
    return nil
end
local function get_sdk()
    local s = rawget(_G, "sdk")
    if type(s) ~= "table" then return nil end
    return s
end
local function singleton(name)
    local sdk = get_sdk()
    if sdk == nil or type(sdk.get_managed_singleton) ~= "function" then return nil end
    return safe(function() return sdk.get_managed_singleton(name) end)
end
local function type_full_name(td)
    if td == nil then return nil end
    local n = safe(function() return td:get_full_name() end)
    if type(n) == "string" and n ~= "" then return n end
    return nil
end
local function read_world_loaded()
    local mgr = singleton(T_SCENE)
    if mgr == nil then return nil end
    local v = safe(function() return mgr:call(SIG_SCENE_IS_LOADED) end)
    if type(v) == "boolean" then return v end
    local vf = safe(function() return mgr:get_field("_IsLoaded") end)
    if type(vf) == "boolean" then return vf end
    return nil
end
local function read_save_busy()
    local mgr = singleton(T_SAVE)
    if mgr == nil then return nil end
    local v = safe(function() return mgr:call(SIG_SAVE_IS_BUSY) end)
    if type(v) == "boolean" then return v end
    return nil
end
local function read_scene_identity()
    local mgr = singleton(T_SCENE)
    if mgr == nil then return nil, nil end
    local list = safe(function() return mgr:call("getCurrentSceneIDHashes()") end)
    if list == nil then return nil, nil end
    local n = safe(function() return list:get_size() end)
    if type(n) ~= "number" or n ~= math.floor(n) or n < 0 or n > 256 then return nil, nil end
    if n == 0 then return nil, 0 end
    local nums = {}
    for i = 0, n - 1 do
        local el = safe(function() return list:get_element(i) end)
        local v = nil
        if type(el) == "number" then v = el
        elseif type(el) == "table" or type(el) == "userdata" then
            v = safe(function() return el:get_field("m_value") end)
        end
        if type(v) ~= "number" then return nil, n end
        nums[#nums + 1] = v
    end
    local sim_scene, shelter_scene = false, false
    for _, v in ipairs(nums) do
        if SIM_SCENES[v] == true then sim_scene = true end
        if SHELTER_SCENES[v] == true then shelter_scene = true end
    end
    table.sort(nums)
    if #nums == 1 then return nums[1], 1, sim_scene, shelter_scene end
    local MOD = 2147483647
    local a, b = 1, 0
    for i = 1, #nums do
        a = (a + (nums[i] % MOD)) % MOD
        b = (b + a) % MOD
    end
    return (a + b * 65521) % MOD, #nums, sim_scene, shelter_scene
end
local function read_main_handle_state()
    local mgr = singleton(T_CHARACTER)
    if mgr == nil then return "unknown" end
    local td = safe(function() return mgr:get_type_definition() end)
    local declared = nil
    if td ~= nil and is_function(td.get_field) then
        local fld = safe(function() return td:get_field(F_CACHED_PLAYER_HANDLE) end)
        if fld ~= nil then declared = type_full_name(safe(function() return fld:get_type() end)) end
    end
    local ok, v = pcall(function() return mgr:get_field(F_CACHED_PLAYER_HANDLE) end)
    if not ok then return "unknown" end
    if v == nil then return "absent" end
    if declared ~= nil and declared ~= EXPECT_PLAYER_HANDLE_TYPE then return "unknown" end
    return "present"
end
local function read_inventory_readable_and_quantity(inv, descriptor)
    if inv == nil then return false, nil end
    local arr = safe(function() return inv:call(SIG_GET_ITEM_IDS) end)
    if arr == nil then return false, nil end
    local q = safe(function() return inv:call(SIG_GET_ITEM_QTY, descriptor.inventory_resource_id) end)
    if type(q) == "number" and q == math.floor(q) then return true, q end
    if type(q) == "table" or type(q) == "userdata" then
        local bv = safe(function() return q:get_field("m_value") end)
        if type(bv) == "number" and bv == math.floor(bv) then return true, bv end
    end
    return true, nil
end
local function read_call_signature_meta()
    local sdk = get_sdk()
    if sdk == nil or type(sdk.find_type_definition) ~= "function" then return nil end
    local td = safe(function() return sdk.find_type_definition(T_INVENTORY) end)
    if td == nil then return nil end
    local m = safe(function() return td:get_method(GRANT_METHOD_SIGNATURE) end)
    if m == nil then return nil end
    local ret = type_full_name(safe(function() return m:get_return_type() end))
    local static = safe(function() return m:is_static() end)
    if type(static) ~= "boolean" then static = nil end
    local nparams = safe(function() return m:get_num_params() end)
    local ptypes = safe(function() return m:get_param_types() end)
    local param_types = {}
    if type(nparams) == "number" and nparams == math.floor(nparams)
            and nparams >= 0 and nparams <= 8 and ptypes ~= nil then
        for i = 1, nparams do
            param_types[i] = type_full_name(safe(function() return ptypes[i] end)) or false
        end
    end
    return { name = EXPECT_METHOD_NAME, return_type = ret, is_static = static, param_types = param_types }
end
local function validate_call_signature_meta(meta)
    if not is_table(meta) then return "metadata is not a table" end
    if meta.return_type ~= EXPECT_RETURN_TYPE then return "return_type mismatch" end
    if meta.is_static ~= EXPECT_STATIC then return "is_static mismatch (want nonstatic)" end
    local pt = meta.param_types
    if not is_table(pt) then return "param_types missing" end
    local n = 0
    for _ in pairs(pt) do n = n + 1 end
    if n ~= #EXPECT_PARAM_TYPES then return "param_types arity mismatch" end
    for i, want in ipairs(EXPECT_PARAM_TYPES) do
        if pt[i] ~= want then return "param_types[" .. i .. "] mismatch (want " .. want .. ")" end
    end
    return nil
end

local _gm_module = nil
local function read_game_mode_ready()
    if _gm_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.game_mode_observer")
        if ok and type(mod) == "table" and type(mod.build) == "function" then _gm_module = mod end
    end
    if _gm_module == nil then return false, "game-mode observer unavailable" end
    local ok, gm = pcall(_gm_module.build)
    if not ok or type(gm) ~= "table" then return false, "game-mode observer raised" end
    if gm.status ~= "ok" then return false, "game mode status is not ok" end
    if gm.manager_present ~= true then return false, "game mode manager not present" end
    if gm.is_in_gameplay ~= true then return false, "not in gameplay" end
    if gm.is_playable ~= true then return false, "not playable" end
    if gm.is_mode_transition_requested ~= false then return false, "mode transition requested/unknown" end
    if gm.current_phase ~= READY_PHASE then return false, "current phase is not " .. tostring(READY_PHASE) end
    return true, nil
end

-- Training-sim guard (fail closed): true only when the campaign sub-mode is known and not the sim sub-mode, and
-- the inventory id list is readable and not the sandbox shape. The scene-hash part of the signature is checked by
-- read_readiness through read_scene_identity. campaign_state_observer.read(sdk, nil, nil): a nil `now` forces a
-- fresh read, never a cached one.
local _cs_module = nil
local function int_of(el)
    if type(el) == "number" then return el end
    if type(el) == "table" or type(el) == "userdata" then
        local v = safe(function() return el:get_field("m_value") end)
        if type(v) == "number" then return v end
    end
    return nil
end
local function read_training_sim_clear(inv)
    if _cs_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.campaign_state_observer")
        if ok and type(mod) == "table" and type(mod.read) == "function" then _cs_module = mod end
    end
    if _cs_module == nil then return false, "campaign-state observer unavailable (training-sim guard)" end
    local sdk = get_sdk()
    if sdk == nil then return false, "sdk unavailable (training-sim guard)" end
    local ok, cs = pcall(_cs_module.read, sdk, nil, nil)
    if not ok or type(cs) ~= "table" then return false, "campaign-state read raised (training-sim guard)" end
    if cs.known ~= true or type(cs.fields) ~= "table" then
        return false, "campaign sub-mode is unknown (training-sim guard)"
    end
    local sm = cs.fields.sub_mode_hash
    if type(sm) ~= "number" or sm ~= math.floor(sm) then
        return false, "campaign sub-mode is unresolved (training-sim guard)"
    end
    if sm == SIM_SUB_MODE_HASH then return false, "in a training sim (campaign sub-mode)" end
    if inv == nil then return false, "inventory unavailable (training-sim guard)" end
    local arr = safe(function() return inv:call(SIG_GET_ITEM_IDS) end)
    if arr == nil then return false, "inventory id list unreadable (training-sim guard)" end
    local n = safe(function() return arr:get_size() end)
    if type(n) ~= "number" or n ~= math.floor(n) or n < 0 then
        return false, "inventory id count unreadable (training-sim guard)"
    end
    if n > 0 and n <= SIM_MAX_RESOURCES then
        for i = 0, n - 1 do
            local v = int_of(safe(function() return arr:get_element(i) end))
            if v == nil then return false, "inventory id unreadable (training-sim guard)" end
            if v == SIM_SENTINEL_RESOURCE then return false, "in a training sim (sandbox inventory)" end
        end
    end
    return true, nil
end

-- Readiness ("can receive items"): every value must be known. The conjunction is world loaded, player handle,
-- stable scene id, save not busy and inventory readable, plus the training-sim guard. There is no menu signal.
local read_perk_unlocked   -- forward declaration (defined with the perk helpers below)
local read_weapon_owned    -- forward declaration (defined with the weapon helpers below)
local read_mod_owned       -- forward declaration (defined with the mod helpers below)
local function read_readiness(inv, descriptor)
    local facts = {}
    local gmok, gmwhy = read_game_mode_ready()
    if not gmok then return false, gmwhy, facts end
    local wl = read_world_loaded()
    if wl ~= true then return false, "world_loaded is not known-true (got " .. tostring(wl) .. ")", facts end
    local handle = read_main_handle_state()
    if handle ~= "present" then
        return false, "main player handle is not present (" .. tostring(handle) .. ")", facts
    end
    local scene_id, scene_count, sim_scene, shelter_scene = read_scene_identity()
    facts.scene_id = scene_id
    if scene_count == nil then return false, "scene identity is unknown", facts end
    if scene_count == 0 then return false, "scene is empty; refusing", facts end
    if scene_id == nil then return false, "scene identity is unreadable", facts end
    if sim_scene ~= false then return false, "in a training sim (sim stage scene)", facts end
    facts.shelter = (shelter_scene ~= false)      -- unknown counts as the Shelter (longer scene-stable wait)
    local busy = read_save_busy()
    if busy ~= false then return false, "save_busy is not known-false (got " .. tostring(busy) .. ")", facts end
    local sim_clear, sim_why = read_training_sim_clear(inv)
    if sim_clear ~= true then return false, tostring(sim_why), facts end
    if validator.kind_of(descriptor) == "capacity_item" then
        -- The capacity perk's _Level must be known (the read-back baseline; an absent perk row is unknown, not 0) and
        -- so must the source quantity (perform_session_native refuses unless it is 0: the conversion converts all
        -- units).
        local cap = validator.capacity_of(descriptor)
        if cap == nil then return false, "capacity conversion row unknown", facts end
        local _, lwhy, lvl = read_perk_unlocked(cap.perk)          -- 3rd value: the integer _Level (nil = unknown)
        if lvl == nil then return false, "capacity perk level unknown: " .. tostring(lwhy), facts end
        local readable, sq = read_inventory_readable_and_quantity(inv, descriptor)
        if not readable or type(sq) ~= "number" then return false, "capacity source quantity unreadable", facts end
        facts.capacity_level, facts.capacity_src_qty = lvl, sq
        return true, nil, facts
    end
    if validator.kind_of(descriptor) == "perk_unlock" then
        local unlocked, uwhy = read_perk_unlocked(descriptor.inventory_resource_id)
        if type(unlocked) ~= "boolean" then return false, "perk state unknown: " .. tostring(uwhy), facts end
        facts.perk_unlocked = unlocked
        return true, nil, facts
    end
    if validator.kind_of(descriptor) == "mod_acquire" then
        local mowned, mwhy = read_mod_owned(descriptor.inventory_resource_id)
        if type(mowned) ~= "boolean" then return false, "mod state unknown: " .. tostring(mwhy), facts end
        facts.mod_owned = mowned
        return true, nil, facts
    end
    if validator.kind_of(descriptor) == "weapon_acquire" then
        local owned, owhy = read_weapon_owned(descriptor.inventory_resource_id)
        if type(owned) ~= "boolean" then return false, "weapon state unknown: " .. tostring(owhy), facts end
        facts.weapon_owned = owned
        return true, nil, facts
    end
    local readable, qty = read_inventory_readable_and_quantity(inv, descriptor)
    if not readable then return false, "inventory is not readable", facts end
    if type(qty) ~= "number" then return false, "fixed-item quantity is unreadable (UNKNOWN); refusing", facts end
    facts.quantity = qty
    return true, nil, facts
end

local function now_clock()
    local ok, t = pcall(os.clock)
    if ok and type(t) == "number" then return t end
    return 0
end
local function now_wall()
    local ok, t = pcall(os.time)
    if ok and type(t) == "number" and t == t and t ~= math.huge and t ~= -math.huge then return t end
    return nil
end

local unpack_args = table.unpack or unpack
local function issue_single_native_call(inv, descriptor)
    if inv == nil or type(inv.call) ~= "function" then
        return false, false, "inventory singleton has no call method"
    end
    local args = { descriptor.inventory_resource_id, descriptor.quantity, nil }
    local ok, ret = pcall(function() return inv:call(GRANT_METHOD_SIGNATURE, unpack_args(args, 1, 3)) end)
    if not ok then return true, false, tostring(ret) end
    return true, true, nil
end

-- ---------------------------------------------------------------------------
-- Perk unlock (kind "perk_unlock"): EnhanceManager.unlockPerk(System.UInt32), signature verified by reflection
-- before every call (else refusal, no call). Ownership is a field read of
-- _EquipmentPerkMainGame._PossessionPerkDict[perk]._Unlock through the enhance_levels observer (no method call).
-- ---------------------------------------------------------------------------
local T_ENHANCE = "app.EnhanceManager"
local PERK_METHOD_SIGNATURE = "unlockPerk(System.UInt32)"
local PERK_EXPECT_PARAM_TYPES = { "System.UInt32" }
local PERK_POSTCHECK_POLLS = 8          -- ~2 s at POLL_HZ=4: _Unlock must read true within this
local function read_perk_signature_meta()
    local sdk = get_sdk()
    if sdk == nil or type(sdk.find_type_definition) ~= "function" then return nil end
    local td = safe(function() return sdk.find_type_definition(T_ENHANCE) end)
    if td == nil then return nil end
    local m = safe(function() return td:get_method(PERK_METHOD_SIGNATURE) end)
    if m == nil then return nil end
    local nparams = safe(function() return m:get_num_params() end)
    local ptypes = safe(function() return m:get_param_types() end)
    local param_types = {}
    if type(nparams) == "number" and nparams == math.floor(nparams) and nparams >= 0 and nparams <= 8
            and ptypes ~= nil then
        for i = 1, nparams do param_types[i] = type_full_name(safe(function() return ptypes[i] end)) or false end
    end
    local static = safe(function() return m:is_static() end)
    if type(static) ~= "boolean" then static = nil end      -- unknown -> nil (refused below)
    return {
        name = safe(function() return m:get_name() end),
        return_type = type_full_name(safe(function() return m:get_return_type() end)),
        is_static = static,
        param_types = param_types,
    }
end
local function validate_perk_signature_meta(meta)
    if not is_table(meta) then return "unlockPerk metadata unavailable" end
    if meta.name ~= "unlockPerk" then return "method name mismatch (want unlockPerk)" end
    if meta.return_type ~= "System.Void" then return "return_type mismatch" end
    if meta.is_static ~= false then return "is_static mismatch (want nonstatic)" end
    local pt = meta.param_types
    if not is_table(pt) then return "param_types missing" end
    local n = 0
    for _ in pairs(pt) do n = n + 1 end
    if n ~= #PERK_EXPECT_PARAM_TYPES then return "param_types arity mismatch" end
    for i, want in ipairs(PERK_EXPECT_PARAM_TYPES) do
        if pt[i] ~= want then return "param_types[" .. i .. "] mismatch (want " .. want .. ")" end
    end
    return nil
end
local _enh_module = nil
-- true / false = _Unlock read; nil, why = unknown (observer unavailable, dict unreadable, perk absent).
-- 3rd value: the row's integer _Level (nil = not a plain integer in [0, 1e6]); the capacity_item read-back.
read_perk_unlocked = function(perk_id)
    if _enh_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.enhance_levels_observer")
        if ok and type(mod) == "table" and type(mod.read) == "function" then _enh_module = mod end
    end
    if _enh_module == nil then return nil, "enhance_levels observer unavailable" end
    local sdk = get_sdk()
    if sdk == nil then return nil, "sdk unavailable" end
    local ok, block = pcall(_enh_module.read, sdk, nil, nil)   -- now=nil: always a fresh read
    if not ok or type(block) ~= "table" or block.known ~= true or type(block.perks) ~= "table" then
        return nil, "perk dictionary unreadable"
    end
    for _, row in ipairs(block.perks) do
        if type(row) == "table" and row.perk_id == perk_id then
            if type(row.unlocked) ~= "boolean" then return nil, "perk unlock flag unknown" end
            local lv = row.level
            if type(lv) ~= "number" or lv ~= math.floor(lv) or lv < 0 or lv > 1000000 then lv = nil end
            return row.unlocked, nil, lv
        end
    end
    return nil, "perk is absent from _PossessionPerkDict"
end
local function issue_perk_call(enh, perk_id)
    if enh == nil or type(enh.call) ~= "function" then return false, false, "EnhanceManager has no call method" end
    local ok, ret = pcall(function() return enh:call(PERK_METHOD_SIGNATURE, perk_id) end)
    if not ok then return true, false, tostring(ret) end
    return true, true, nil
end

-- ---------------------------------------------------------------------------
-- Capacity items (kind "capacity_item", family "capacity"): Cartridge Holder 3940343410 and Storage Expander
-- 1931569026. One call, InventoryManager.acquireInventoryItem(src, 1, nil), which runs acquireInventoryItemMain plus
-- the conversion (without it the source stays unconverted). The signature is verified by reflection first, else
-- capacity_unavailable and no call. The conversion adds +1 _Level to the capacity perk (no max clamp), so it is
-- allowed only when the source quantity is 0 beforehand (it converts all held units).
-- Read-back: _PossessionPerkDict[perk]._Level, polled for PERK_POSTCHECK_POLLS. Exactly before+1 is "acquired"; a
-- fault, any other level or no change in the window is "unconfirmed", which is ambiguous and halts. (No extra
-- top-level locals here: the main chunk is at Lua's 200-local limit.)
-- ---------------------------------------------------------------------------

-- Generic live-reflection check of one method object (name, return type, nonstatic, params).
local function method_meta(m)
    if m == nil then return nil end
    local nparams = safe(function() return m:get_num_params() end)
    local ptypes = safe(function() return m:get_param_types() end)
    local param_types = {}
    if type(nparams) == "number" and nparams == math.floor(nparams) and nparams >= 0 and nparams <= 8
            and ptypes ~= nil then
        for i = 1, nparams do param_types[i] = type_full_name(safe(function() return ptypes[i] end)) or false end
    end
    local static = safe(function() return m:is_static() end)
    if type(static) ~= "boolean" then static = nil end
    return { name = safe(function() return m:get_name() end),
             return_type = type_full_name(safe(function() return m:get_return_type() end)),
             is_static = static, param_types = param_types }
end
local function check_method_meta(meta, name, ret, params)
    if not is_table(meta) then return name .. " metadata unavailable" end
    if meta.name ~= name then return "method name mismatch (want " .. name .. ")" end
    if ret ~= nil and meta.return_type ~= ret then return "return_type mismatch" end
    if meta.is_static ~= false then return "is_static mismatch (want nonstatic)" end
    local pt = meta.param_types
    if not is_table(pt) then return "param_types missing" end
    local n = 0
    for _ in pairs(pt) do n = n + 1 end
    if n ~= #params then return "param_types arity mismatch" end
    for i, want in ipairs(params) do
        if pt[i] ~= want then return "param_types[" .. i .. "] mismatch (want " .. want .. ")" end
    end
    return nil
end
-- The verified method object of type_name (full signature first, then by name), else nil + why.
local function find_verified_method(type_name, name, ret, params)
    local sdk = get_sdk()
    if sdk == nil or type(sdk.find_type_definition) ~= "function" then return nil, "sdk unavailable" end
    local td = safe(function() return sdk.find_type_definition(type_name) end)
    if td == nil then return nil, type_name .. " type unavailable" end
    local m = safe(function() return td:get_method(name .. "(" .. table.concat(params, ", ") .. ")") end)
        or safe(function() return td:get_method(name) end)
    if m == nil then return nil, name .. " method unavailable" end
    local why = check_method_meta(method_meta(m), name, ret, params)
    if why ~= nil then return nil, why end
    return m, nil
end

-- ---------------------------------------------------------------------------
-- Weapon delivery (kind "weapon_acquire"). InventoryManager.acquireWeaponItem is never called: with a nil callback
-- it throws after placing the weapon and the aborted call crashes the game.
--   Gadget weapon with a vacant gadget slot (getVacantGadgetSlot(id) in Secondary..Secondary_7): one call,
--     InventoryManager.acquireItem(AcquisitionItemInfo.generateNewWeapon(id), nil). Read-back: hasGadgetFromID goes
--     false to true (a clean return with presence still false is ambiguous). Then unlockWeapon(id) if not unlocked.
--   Gadget weapon with a verified absence of a vacant slot (plan "acquire_swap"): the same in-frame acquireItem call;
--     the game opens its native swap menu and first-get popup. Unit bit 0x80 is set at call time, so it does not tell
--     a swap from a decline. The post-check is a read-only poll (up to WEAPON_GATES.swap_decision): hasGadgetFromID
--     true is "acquired" (swapped in); 0x80 set, never present and the UI calm is "acquired_not_slotted" (declined;
--     printable). Both then get one in-frame unlockWeapon. Nothing observed is "unconfirmed".
--   Any weapon in the Shelter, a gadget weapon whose vacant slot cannot be verified, and every primary or
--     unknown-category weapon: no acquire call, only WeaponManager.unlockWeapon(id). Read-back isUnlockWeapon false
--     to true gives "unlocked_printable" (equipped at the Tram Terminal). Already unlocked gives "already_owned".
-- Methods and types are verified by reflection before every call; anything unverifiable means no call. A Lua error
-- from the acquire or unlock call is an ambiguous hard stop. Ownership (unit bit 0x80) is a field read through the
-- state_units observer module; unknown means not ready.
-- ---------------------------------------------------------------------------
local T_WEAPON_INFO = "app.WeaponItemInfo"
local ACQUIRE_ITEM_NAME = "acquireItem"
local ACQUIRE_ITEM_PARAM_TYPES = { "app.AcquisitionItemInfo", "app.InventoryManager.AcquireItemOptions" }
local WEAPON_OWNED_MASK = 0x80
local WEAPON_POSTCHECK_POLLS = 8   -- ~2 s at POLL_HZ=4: hasGadgetFromID must read true within this
-- Precondition gates (weapon requests only; the mod path uses mod_gate_check below). Test host adjusts the fields.
local WEAPON_GATES = {
    scene_stable = 5,            -- scene identity unchanged for this long
    scene_stable_shelter = 20,   -- ... in the Shelter
    spacing = 15,                -- since the previous weapon call (acquire or unlock)
    -- acquire_swap (gadget, all slots full): swap_decision seconds of read-only waiting for the player's swap-menu
    -- decision; swap_grace: a declined weapon (0x80 set, not slotted) is concluded once the pause list was empty and
    -- the UI quiet for this long (otherwise the full window runs out).
    swap_decision = 300,
    swap_grace = 10,
    -- Swapped in (hasGadgetFromID true: the game already ran the swap): the follow-up unlockWeapon needs only the
    -- pause list empty and UI quiet >= swap_unlock_quiet, held for swap_unlock_grace (each capped by the full values
    -- above). The vacant-slot plan calls unlockWeapon in the same frame as acquireItem, while the first-get window
    -- opens.
    swap_unlock_quiet = 4,
    swap_unlock_grace = 2,
}
-- Weapon path: no popup_capture hook activity (any kind) for this long. The pause-list gate applies in addition.
local WEAPON_UI_QUIET_SECONDS = 5
-- Mod path (mod_gate_check): its own, shorter gates; mods have not faulted at short waits.
local MOD_SETTLE_SECONDS = 8          -- readiness held continuously this long
local MOD_UI_QUIET_SECONDS = 4        -- no popup_capture hook activity for this long
-- Gadget-class weapons, proven to appear in a secondary slot after the vanilla acquire (hasGadgetFromID true). The
-- list is conservative: every other weapon (Pulse Carbine 1028629837, Grip Gun 775612873, any unknown category) is
-- primary-like and unlock-only. Mirrors bridge/native_session_grant.WEAPON_GADGET_IDS.
local GADGET_WEAPONS = {
    [163051433] = true,    -- Shockwave Gun
    [713657173] = true,    -- Drone Hive
    [3183340999] = true,   -- Code Generator
    [1107688515] = true,   -- Lim Cannon
    [860467045] = true,    -- Charge Piercer
    [2427932221] = true,   -- Stasis Net
    -- Same category path; each weapon is treated with the same fail-closed ambiguity handling.
    [494541585] = true,    -- Jackhammer
    [3613536690] = true,   -- Photon Laser
    [3320209826] = true,   -- Homing Missiles
    [2620883957] = true,   -- Riot Blaster
    [2600790876] = true,   -- Sticky Bombs
    [4281100518] = true,   -- Hacking Mines
    [1504483110] = true,   -- Decoy Generator
    [2629333698] = true,   -- Impact Barrier
}
local T_GADGET_HAS_METHOD = "hasGadgetFromID"
local WEAPON_INFO_FIELDS = { { "_ID", "System.UInt32" }, { "_RemainingBulletNum", "System.Int32" } }
-- An app.WeaponItemInfo (and, as 4th return, its owning AcquisitionItemInfo, the acquireItem argument) made by the
-- game's own static factory app.AcquisitionItemInfo.generateNewWeapon(System.UInt32) -> app.AcquisitionItemInfo (its
-- _WeaponInfo), verified by reflection and read-back, else nil + why. No field is written; the game's own
-- _RemainingBulletNum is returned as the third value (recorded in the response facts).
local T_ACQ_INFO = "app.AcquisitionItemInfo"
local function build_weapon_info(weapon_id)
    local sdk = get_sdk()
    if sdk == nil or type(sdk.find_type_definition) ~= "function" then return nil, "sdk unavailable" end
    local td = safe(function() return sdk.find_type_definition(T_WEAPON_INFO) end)
    if td == nil then return nil, T_WEAPON_INFO .. " type unavailable" end
    if safe(function() return td:is_value_type() end) ~= false then return nil, "not a known reference type" end
    for _, spec in ipairs(WEAPON_INFO_FIELDS) do
        local f = safe(function() return td:get_field(spec[1]) end)
        if f == nil then return nil, "field " .. spec[1] .. " unavailable" end
        if type_full_name(safe(function() return f:get_type() end)) ~= spec[2] then
            return nil, "field " .. spec[1] .. " type mismatch (want " .. spec[2] .. ")"
        end
        if safe(function() return f:is_static() end) ~= false then return nil, "field " .. spec[1]
            .. " not an instance field" end
    end
    local atd = safe(function() return sdk.find_type_definition(T_ACQ_INFO) end)
    if atd == nil then return nil, T_ACQ_INFO .. " type unavailable" end
    local fm = safe(function() return atd:get_method("generateNewWeapon") end)
    if fm == nil then return nil, "generateNewWeapon unavailable" end
    local meta = method_meta(fm)
    if not is_table(meta) or meta.name ~= "generateNewWeapon" then return nil,
        "generateNewWeapon metadata unavailable" end
    if meta.is_static ~= true then return nil, "generateNewWeapon is not static" end
    if meta.return_type ~= T_ACQ_INFO then return nil, "generateNewWeapon return_type mismatch" end
    local pt, n = meta.param_types, 0
    if not is_table(pt) then return nil, "generateNewWeapon param_types missing" end
    for _ in pairs(pt) do n = n + 1 end
    if n ~= 1 or pt[1] ~= "System.UInt32" then return nil, "generateNewWeapon param_types mismatch (want System.UInt32)"
        end
    local okc, acq = pcall(function() return fm:call(nil, weapon_id) end)
    if not okc then return nil, "generateNewWeapon raised: " .. tostring(acq) end
    if acq == nil then return nil, "generateNewWeapon returned nil" end
    if type_full_name(safe(function() return acq:get_type_definition() end)) ~= T_ACQ_INFO then
        return nil, "generateNewWeapon result type mismatch"
    end
    local obj = safe(function() return acq:get_field("_WeaponInfo") end)
    if obj == nil then obj = safe(function() return acq:call("get__WeaponInfo") end) end
    if obj == nil then obj = safe(function() return acq:call("get_WeaponInfo") end) end
    if obj == nil then return nil, "_WeaponInfo nil" end
    if type_full_name(safe(function() return obj:get_type_definition() end)) ~= T_WEAPON_INFO then
        return nil, "_WeaponInfo type mismatch"
    end
    if safe(function() return obj:get_field("_ID") end) ~= weapon_id then return nil, "_WeaponInfo _ID mismatch" end
    return obj, nil, safe(function() return obj:get_field("_RemainingBulletNum") end), acq
end
local _su_module = nil
local function read_weapon_bits(weapon_id)
    if _su_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.state_units_observer")
        if ok and type(mod) == "table" and type(mod.read) == "function" then _su_module = mod end
    end
    if _su_module == nil then return nil, "state_units observer unavailable" end
    local sdk = get_sdk()
    if sdk == nil then return nil, "sdk unavailable" end
    -- The module's index cache follows the last watch list: drop it before and after this one-hash read so
    -- neither this read nor a shared observer reads a stale index.
    if type(_su_module.reset) == "function" then pcall(_su_module.reset) end
    local ok, block = pcall(_su_module.read, sdk, { weapon_id }, nil, nil)
    if type(_su_module.reset) == "function" then pcall(_su_module.reset) end
    if not ok or type(block) ~= "table" or block.known ~= true or type(block.units) ~= "table" then
        return nil, "state units unreadable"
    end
    for _, row in ipairs(block.units) do
        if type(row) == "table" and row.hash == weapon_id then
            local bits = row.bits
            if type(bits) ~= "number" or bits ~= math.floor(bits) or bits < 0 then
                return nil, "weapon unit absent or unreadable"
            end
            return bits, nil
        end
    end
    return nil, "weapon unit absent"
end
-- true / false = unit bit 0x80 read; nil, why = unknown (observer unavailable, unit absent/unreadable).
read_weapon_owned = function(weapon_id)
    local bits, why = read_weapon_bits(weapon_id)
    if bits == nil then return nil, why end
    return (math.floor(bits / WEAPON_OWNED_MASK) % 2) == 1, nil
end
-- ---------------------------------------------------------------------------
-- Weapon loadout unlock, only after the acquire is confirmed (unit bit 0x80 set): the printer's unlock
-- (PurchaseWeaponInfo._Unlock plus unit bit 0x04) makes a weapon equippable at the Tram Terminal.
-- WeaponManager.unlockWeapon(System.UInt32) is verified by reflection before the call; isUnlockWeapon(id) and the
-- _Unlock entry are read before and after. Purchase and printer methods are never called (they cost Lunafilament).
-- The acquire is the delivery: an unlock problem never makes it ambiguous, it is only reported as
-- weapon_unlock_result in {unlocked, already_unlocked, unlock_unavailable (no call), unlock_unconfirmed (called,
-- post-read not true), unlock_faulted}. Bit 0x04 is recorded, not required.
-- ---------------------------------------------------------------------------
local T_WEAPON_MGR = "app.WeaponManager"
local _wl_module = nil
local function read_weapon_table_unlock(weapon_id)
    if _wl_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.weapon_levels_observer")
        if ok and type(mod) == "table" and type(mod.read) == "function" then _wl_module = mod end
    end
    local sdk = get_sdk()
    if _wl_module == nil or sdk == nil then return nil end
    local ok, block = pcall(_wl_module.read, sdk, nil, nil)
    if not ok or type(block) ~= "table" or block.known ~= true or type(block.weapons) ~= "table" then return nil end
    for _, row in ipairs(block.weapons) do
        if type(row) == "table" and row.weapon_id == weapon_id and type(row.unlocked) == "boolean" then
            return row.unlocked
        end
    end
    return nil
end
local function weapon_unlock_after_acquire(weapon_id)
    local f = { weapon_unlock_result = "unlock_unavailable" }
    local mgr = singleton(T_WEAPON_MGR)
    if mgr == nil then return f end
    local um = find_verified_method(T_WEAPON_MGR, "unlockWeapon", "System.Void", { "System.UInt32" })
    local qm = find_verified_method(T_WEAPON_MGR, "isUnlockWeapon", "System.Boolean", { "System.UInt32" })
    if um == nil or qm == nil or type(um.call) ~= "function" or type(qm.call) ~= "function" then return f end
    local function is_unlocked() return safe(function() return qm:call(mgr, weapon_id) end) end
    local before = is_unlocked()
    if type(before) ~= "boolean" then return f end           -- state unknown: fail closed, no call
    f.weapon_unlocked_before = before
    f.weapon_table_unlock_before = read_weapon_table_unlock(weapon_id)
    if before == true or f.weapon_table_unlock_before == true then
        f.weapon_unlock_result = "already_unlocked"
    else
        local ok = pcall(function() return um:call(mgr, weapon_id) end)
        if not ok then
            f.weapon_unlock_result = "unlock_faulted"
        else
            local after = is_unlocked()
            f.weapon_unlock_result = (after == true) and "unlocked" or "unlock_unconfirmed"
        end
    end
    f.weapon_unlocked_after = is_unlocked()
    f.weapon_table_unlock_after = read_weapon_table_unlock(weapon_id)
    local bits = read_weapon_bits(weapon_id)
    if type(bits) == "number" then f.weapon_unit_bit04 = (math.floor(bits / 4) % 2) == 1 end
    return f
end
-- ---------------------------------------------------------------------------
-- Weapon gates (defer = no call, readable reason). The settle time is tracked at poll rate from frame_tick (cheap
-- reads only), so a weapon arriving after minutes of stable play is not delayed. UI quiet reads
-- popup_capture_observer.last_activity_clock() and fails closed when unavailable.
-- ---------------------------------------------------------------------------
local _settle = { since = nil, scene = nil }
local function settle_update()
    local gmok = read_game_mode_ready()
    local sid, cnt = nil, nil
    if gmok then sid, cnt = read_scene_identity() end
    if not gmok or cnt == nil or cnt == 0 or sid == nil then
        _settle.since, _settle.scene, _settle.scene_changes, _settle.scene_since = nil, nil, nil, nil
        return
    end
    -- Reset only on readiness loss (above), not on scene changes.
    if _settle.since == nil then _settle.since = now_clock() end
    if _settle.scene ~= nil and _settle.scene ~= sid then _settle.scene_changes = (_settle.scene_changes or 0) + 1 end
    -- scene-stable gate
    if _settle.scene ~= sid or _settle.scene_since == nil then _settle.scene_since = now_clock() end
    _settle.scene = sid
end
local _pc_module = nil
local function read_ui_quiet()
    if _pc_module == nil then
        local ok, mod = pcall(require, "pragmata_ap.popup_capture_observer")
        if ok and type(mod) == "table" and type(mod.last_activity_clock) == "function" then _pc_module = mod end
    end
    if _pc_module == nil then return nil end
    local ok, last, armed = pcall(_pc_module.last_activity_clock)
    if not ok or armed ~= true then return nil end
    if last == nil then return 86400 end                      -- armed, no activity seen yet
    if type(last) ~= "number" or last ~= last then return nil end
    return math.min(86400, math.max(0, now_clock() - last))
end
-- Returns (true) or (false, reason). Records settle_seconds / ui_quiet_seconds in facts.
local function mod_gate_check(facts, scene_id)
    local now = now_clock()
    if _settle.since == nil then _settle.since, _settle.scene = now, scene_id end   -- not tracked yet
    facts.weapon_scene_changes = _settle.scene_changes or 0
    local settled = math.max(0, now - _settle.since)
    facts.weapon_settle_seconds = math.floor(settled)
    if settled < MOD_SETTLE_SECONDS then
        return false, "mod settle gate: ready only " .. fmt_int(settled) .. " s of " .. fmt_int(MOD_SETTLE_SECONDS)
            .. " s"
    end
    local quiet = read_ui_quiet()
    if quiet == nil then return false, "popup capture unavailable (mod UI-quiet gate)" end
    facts.weapon_ui_quiet_seconds = math.floor(quiet)
    if quiet < MOD_UI_QUIET_SECONDS then
        return false, "mod UI-quiet gate: popup activity " .. fmt_int(quiet) .. " s ago (need "
            .. fmt_int(MOD_UI_QUIET_SECONDS) .. " s)"
    end
    return true, nil
end
-- InventoryManager.hasGadgetFromID(UInt32) : Boolean, verified by reflection. true/false, or nil
-- (unverified/unreadable).
local function read_weapon_present(inv, weapon_id)
    local m = find_verified_method(T_INVENTORY, T_GADGET_HAS_METHOD, "System.Boolean", { "System.UInt32" })
    if m == nil or type(m.call) ~= "function" then return nil end
    local v = safe(function() return m:call(inv, weapon_id) end)
    if type(v) == "boolean" then return v end
    return nil
end
-- InventoryManager.getVacantGadgetSlot(UInt32) : app.GadgetSlotType, verified by reflection. true = a
-- Secondary..Secondary_7 slot (enum 1..7) is vacant; false = anything else; nil = unverified, unreadable or raised
-- (the caller then makes no acquire call).
local function read_vacant_gadget_slot(inv, weapon_id)
    local m = find_verified_method(T_INVENTORY, "getVacantGadgetSlot", "app.GadgetSlotType", { "System.UInt32" })
    if m == nil or type(m.call) ~= "function" then return nil end
    local ok, v = pcall(function() return m:call(inv, weapon_id) end)
    if not ok or v == nil then return nil end
    if type(v) ~= "number" then
        v = safe(function() return v:get_field("value__") end)
        if type(v) ~= "number" then return nil end
    end
    if v ~= math.floor(v) then return nil end
    return v >= 1 and v <= 7
end
-- WeaponManager.isUnlockWeapon(UInt32) : Boolean, verified by reflection. true/false, or nil (unverified/unreadable).
local function read_weapon_unlocked(weapon_id)
    local mgr = singleton(T_WEAPON_MGR)
    if mgr == nil then return nil end
    local qm = find_verified_method(T_WEAPON_MGR, "isUnlockWeapon", "System.Boolean", { "System.UInt32" })
    if qm == nil or type(qm.call) ~= "function" then return nil end
    local v = safe(function() return qm:call(mgr, weapon_id) end)
    if type(v) == "boolean" then return v end
    return nil
end
-- app.PauseManager._CurrentPauseList (List<PauseInfo>) size (field read only).
-- Returns n, or nil + why (unreadable: the weapon request is deferred, fail closed).
local function read_pause_count()
    local mgr = singleton("app.PauseManager")
    if mgr == nil then return nil, "PauseManager unavailable" end
    local list = safe(function() return mgr:get_field("_CurrentPauseList") end)
    if list == nil then return nil, "pause list unreadable" end
    local n = safe(function() return list:get_field("_size") end)
    if type(n) ~= "number" then n = safe(function() return list:call("get_Count") end) end
    if type(n) ~= "number" or n ~= math.floor(n) or n < 0 or n > 4096 then return nil, "pause list size unreadable" end
    return n, nil
end
-- Weapon preconditions (defer = no call, readable reason), on top of read_readiness: the scene id unchanged for
-- scene_stable seconds (scene_stable_shelter in the Shelter), the pause list empty, and no popup_capture hook
-- activity for WEAPON_UI_QUIET_SECONDS.
local function weapon_preconditions_check(facts, scene_id, shelter)
    local now = now_clock()
    if _settle.scene ~= scene_id or _settle.scene_since == nil then
        _settle.scene, _settle.scene_since = scene_id, now
    end
    local stable = math.max(0, now - _settle.scene_since)
    facts.weapon_scene_stable_seconds = math.floor(stable)
    facts.weapon_scene_changes = _settle.scene_changes or 0
    local need = shelter and WEAPON_GATES.scene_stable_shelter or WEAPON_GATES.scene_stable
    if stable < need then
        return false, "weapon scene-stable gate: scene unchanged only " .. fmt_int(stable) .. " s of " .. fmt_int(need)
            .. " s" .. (shelter and " (Shelter)" or "")
    end
    local pn, pwhy = read_pause_count()
    if pn == nil then return false, "weapon pause gate: " .. tostring(pwhy) end
    facts.weapon_pause_entries = pn
    if pn > 0 then return false, "weapon pause gate: pause list has " .. fmt_int(pn) .. " entries" end
    local quiet = read_ui_quiet()
    if quiet == nil then return false, "popup capture unavailable (weapon UI-quiet gate)" end
    facts.weapon_ui_quiet_seconds = math.floor(quiet)
    if quiet < WEAPON_UI_QUIET_SECONDS then
        return false, "weapon UI-quiet gate: popup activity " .. fmt_int(quiet) .. " s ago (need "
            .. fmt_int(WEAPON_UI_QUIET_SECONDS) .. " s)"
    end
    return true, nil
end
-- Pacing, checked only when a weapon call is about to be made: at least `spacing` seconds since the previous weapon
-- call.
local function weapon_spacing_check(facts)
    local last = _settle.last_weapon_call
    if last == nil then return true, nil end
    local since = math.max(0, now_clock() - last)
    facts.weapon_since_last_call_seconds = math.floor(since)
    if since < WEAPON_GATES.spacing then
        return false, "weapon spacing gate: " .. fmt_int(since) .. " s since the previous weapon call (need "
            .. fmt_int(WEAPON_GATES.spacing) .. " s)"
    end
    return true, nil
end
-- Re-entrancy marker read by weapon_pickup_observer: hooks firing synchronously inside this call tag their event
-- ap_grant_flag = true. Set right before the call and cleared right after it, on the error path too.
local AP_GRANT_FLAG_KEY = "__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__"
-- ONE InventoryManager.acquireItem(AcquisitionItemInfo, nil). Returns issued, returned, err.
local function issue_acquire_item_call(m, inv, acq, weapon_id)
    if m == nil or type(m.call) ~= "function" then return false, false, "verified method has no call" end
    pcall(function() rawset(_G, AP_GRANT_FLAG_KEY, { weapon_id = weapon_id, t = os.clock() }) end)
    local ok, ret = pcall(function() return m:call(inv, acq, nil) end)
    pcall(rawset, _G, AP_GRANT_FLAG_KEY, nil)
    if not ok then return true, false, tostring(ret) end
    return true, true, nil
end

-- ---------------------------------------------------------------------------
-- Mod acquire (kind "mod_acquire", family "mod"): InventoryManager.acquirePerk(app.PerkItemInfo,
-- AcquireItemOptions) -> app.PerkItemInfo, called with (info, nil). The info is the _PerkInfo of the game's static
-- factory app.AcquisitionItemInfo.generateNewPerk(uint item, uint perk) with item 629542793. The factory,
-- acquirePerk and the read-back (_ItemID/_PerkID/_Count) are verified before every call; anything unverifiable gives
-- mod_result "mod_unavailable", a refusal and no call. Ownership means EnhanceManager.getAcquiredPassiveSkillIDs()
-- contains the perk id; if that is unreadable the request is not ready.
-- ---------------------------------------------------------------------------
local T_PERK_INFO = "app.PerkItemInfo"
local MOD_ITEM_ID = 629542793
local MOD_METHOD_NAME = "acquirePerk"
local MOD_EXPECT_PARAM_TYPES = { "app.PerkItemInfo", "app.InventoryManager.AcquireItemOptions" }
local MOD_POSTCHECK_POLLS = 8
local function build_mod_info(perk_id, facts)
    local sdk = get_sdk()
    if sdk == nil or type(sdk.find_type_definition) ~= "function" then return nil, "sdk unavailable" end
    local td = safe(function() return sdk.find_type_definition(T_PERK_INFO) end)
    if td == nil then return nil, T_PERK_INFO .. " type unavailable" end
    if safe(function() return td:is_value_type() end) ~= false then return nil,
        "PerkItemInfo not a known reference type" end
    local atd = safe(function() return sdk.find_type_definition(T_ACQ_INFO) end)
    if atd == nil then return nil, T_ACQ_INFO .. " type unavailable" end
    local fm = safe(function() return atd:get_method("generateNewPerk") end)
    if fm == nil then return nil, "generateNewPerk unavailable" end
    local meta = method_meta(fm)
    if not is_table(meta) or meta.name ~= "generateNewPerk" then return nil, "generateNewPerk metadata unavailable" end
    if meta.is_static ~= true then return nil, "generateNewPerk is not static" end
    if meta.return_type ~= T_ACQ_INFO then return nil, "generateNewPerk return_type mismatch" end
    local pt, n = meta.param_types, 0
    if not is_table(pt) then return nil, "generateNewPerk param_types missing" end
    for _ in pairs(pt) do n = n + 1 end
    if n ~= 2 or pt[1] ~= "System.UInt32" or pt[2] ~= "System.UInt32" then
        return nil, "generateNewPerk param_types mismatch (want UInt32, UInt32)"
    end
    local okc, acq = pcall(function() return fm:call(nil, MOD_ITEM_ID, perk_id) end)
    if not okc then return nil, "generateNewPerk raised: " .. tostring(acq) end
    if acq == nil then return nil, "generateNewPerk returned nil" end
    if type_full_name(safe(function() return acq:get_type_definition() end)) ~= T_ACQ_INFO then
        return nil, "generateNewPerk result type mismatch"
    end
    local obj = safe(function() return acq:get_field("_PerkInfo") end)
    if obj == nil then obj = safe(function() return acq:call("get__PerkInfo") end) end
    if obj == nil then obj = safe(function() return acq:call("get_PerkInfo") end) end
    if obj == nil then return nil, "_PerkInfo nil" end
    if type_full_name(safe(function() return obj:get_type_definition() end)) ~= T_PERK_INFO then
        return nil, "_PerkInfo type mismatch"
    end
    local function rd(name)
        local v = safe(function() return obj:get_field(name) end)
        if v == nil then v = safe(function() return obj:call("get" .. name) end) end
        return v
    end
    if rd("_ItemID") ~= MOD_ITEM_ID then return nil, "_PerkInfo _ItemID read-back mismatch" end
    if rd("_PerkID") ~= perk_id then return nil, "_PerkInfo _PerkID read-back mismatch" end
    -- The factory leaves _Count at -1 (a sentinel: no level entry), and onAcquireItem does counter += _Count, so -1
    -- would decrement. Exactly -1 or 0 is set to 1 on our own fresh object through a reflection-verified Int32
    -- instance field and read back as 1; 1 stays unchanged; anything else (including unreadable) is refused.
    local cnt = rd("_Count")
    facts.mod_factory_count_type = type(cnt)
    if type(cnt) == "number" then facts.mod_factory_count = cnt end
    if cnt == 1 then facts.mod_count_set = false; return obj, nil end
    if cnt ~= 0 and cnt ~= -1 then return nil, "_PerkInfo _Count unexpected (want -1, 0 or 1; got " .. tostring(cnt)
        .. ")" end
    local fld = safe(function() return td:get_field("_Count") end)
    if fld == nil then return nil, "PerkItemInfo._Count field metadata unavailable" end
    if safe(function() return fld:is_static() end) ~= false then return nil,
        "_Count is not a verified instance field" end
    local ftd = safe(function() return fld:get_type() end)
    if type_full_name(ftd) ~= "System.Int32" then return nil, "_Count field type is not System.Int32" end
    local okw = pcall(function() obj:set_field("_Count", 1) end)
    if not okw then return nil, "_Count write raised" end
    facts.mod_count_set = true
    if rd("_Count") ~= 1 then return nil, "_PerkInfo _Count read-back mismatch after write (want 1)" end
    if rd("_ItemID") ~= MOD_ITEM_ID or rd("_PerkID") ~= perk_id then return nil,
        "_PerkInfo ids changed after _Count write" end
    return obj, nil
end
-- true / false = perk id in EnhanceManager.getAcquiredPassiveSkillIDs(); nil, why = unknown.
read_mod_owned = function(perk_id)
    local enh = singleton(T_ENHANCE)
    if enh == nil then return nil, "EnhanceManager singleton unavailable" end
    local m = find_verified_method(T_ENHANCE, "getAcquiredPassiveSkillIDs", nil, {})
    if m == nil then return nil, "getAcquiredPassiveSkillIDs unverifiable" end
    local arr = safe(function() return m:call(enh) end)
    if arr == nil then return nil, "passive skill id list unreadable" end
    local n = safe(function() return arr:get_size() end)
    if type(n) ~= "number" or n ~= math.floor(n) or n < 0 then return nil, "passive skill id count unreadable" end
    local found = false
    for i = 0, n - 1 do
        local v = int_of(safe(function() return arr:get_element(i) end))
        if v == nil then return nil, "passive skill id unreadable" end
        if v == perk_id then found = true end
    end
    return found, nil
end
local function issue_mod_call(m, inv, info, perk_id)
    if m == nil or type(m.call) ~= "function" then return false, false, "verified method has no call" end
    pcall(function() rawset(_G, AP_GRANT_FLAG_KEY, { mod_id = perk_id, t = os.clock() }) end)
    local ok, ret = pcall(function() return m:call(inv, info, nil) end)
    pcall(rawset, _G, AP_GRANT_FLAG_KEY, nil)
    if not ok then return true, false, tostring(ret) end
    return true, true, nil
end


-- ===========================================================================
-- Capped file read, ASCII JSON and write-never-overwrite.
-- ===========================================================================
local function read_capped(path)
    local ok, f = pcall(io.open, path, "rb")
    if not ok then return nil, "open raised: " .. tostring(f) end
    if f == nil then return nil, nil end
    local rok, raw, rerr = pcall(function() return f:read(READ_CHUNK) end)
    if not rok then pcall(function() f:close() end); return nil, "read raised: " .. tostring(raw) end
    if raw == nil and rerr ~= nil then pcall(function() f:close() end); return nil, "read failed: "
        .. tostring(rerr) end
    local cok, cres, cerr = pcall(function() return f:close() end)
    if not cok then return nil, "close raised: " .. tostring(cres) end
    if cres == nil and cerr ~= nil then return nil, "close failed: " .. tostring(cerr) end
    if raw == nil or #raw == 0 then return nil, nil end
    if #raw > MAX_FILE_BYTES then return nil, "file exceeds " .. tostring(MAX_FILE_BYTES) .. " bytes" end
    return raw, nil
end

local function file_exists(path)
    local ok, f = pcall(io.open, path, "rb")
    if not ok then return true end            -- unknown: treat as existing (never overwrite)
    if f == nil then return false end
    pcall(function() f:close() end)
    return true
end

local function raw_reject_backslash(text)
    for i = 1, #text do
        local b = string.byte(text, i)
        if b == 0x5C then return false, "backslash escape refused in text (no escapes)" end
        if (b < 0x20 and b ~= 0x09 and b ~= 0x0A and b ~= 0x0D) or b > 0x7E then
            return false, "non-ASCII or control byte in text"
        end
    end
    return true, nil
end

-- Returns (table, nil) or (nil, reason, permanent); permanent is true for a byte-level refusal.
local function decode_json_object(text)
    local bok, berr = raw_reject_backslash(text)
    if not bok then return nil, "precheck: " .. tostring(berr), true end
    if type(json) ~= "table" or type(json.load_string) ~= "function" then
        return nil, "json.load_string unavailable", false
    end
    local dok, decoded = pcall(json.load_string, text)
    if not dok then return nil, "json.load_string raised: " .. tostring(decoded), false end
    if decoded == nil then return nil, "json.load_string returned nil (invalid/partial JSON)", false end
    if type(decoded) ~= "table" then return nil, "not a JSON object", true end
    return decoded, nil, false
end

local function enc_string(s)
    local out = s:gsub('[%z\1-\31\\"]', function(ch)
        if ch == '"' then return '\\"' end
        if ch == '\\' then return '\\\\' end
        return string.format("\\u%04x", string.byte(ch))
    end)
    return '"' .. out .. '"'
end
local function enc_value(v)
    local tv = type(v)
    if v == nil then return "null"
    elseif tv == "boolean" then return v and "true" or "false"
    elseif tv == "number" then return fmt_int(v)
    elseif tv == "string" then return enc_string(v) end
    return "null"
end
local function encode_entries(entries)
    local parts = {}
    for _, kv in ipairs(entries) do
        local v = kv[2]
        local enc
        if type(v) == "table" and type(v.__json) == "string" then enc = v.__json else enc = enc_value(v) end
        parts[#parts + 1] = enc_string(kv[1]) .. ":" .. enc
    end
    return "{" .. table.concat(parts, ",") .. "}"
end
local function descriptor_json(d)
    d = d or validator.DESCRIPTOR
    local pts = {}
    for _, pt in ipairs(d.method_param_types) do pts[#pts + 1] = enc_string(pt) end
    return encode_entries({
        { "ap_item_id", d.ap_item_id },
        { "inventory_resource_id", d.inventory_resource_id },
        { "quantity", d.quantity },
        { "method_name", d.method_name },
        { "method_param_types", { __json = "[" .. table.concat(pts, ",") .. "]" } },
        { "method_return_type", d.method_return_type },
        { "options_proposal", d.options_proposal },
        { "options_tested", d.options_tested },
    })
end

-- Writes a new file; refuses (returns false, "exists") if the path already exists.
local function write_new(path, text)
    if file_exists(path) then return false, "exists" end
    local ok, f, oerr = pcall(io.open, path, "w")
    if not ok then return false, "open raised: " .. tostring(f) end
    if f == nil then return false, "open failed: " .. tostring(oerr) end
    local wok, werr = f:write(text)
    if wok == nil then pcall(function() f:close() end); return false, "write failed: " .. tostring(werr) end
    local fok, ferr = pcall(function() f:flush() end)
    if not fok then pcall(function() f:close() end); return false, "flush raised: " .. tostring(ferr) end
    local cok, cerr = f:close()
    if cok == nil and cerr ~= nil then return false, "close failed: " .. tostring(cerr) end
    return true, nil
end

local function mint_runner_token()
    local t = 0
    local ok_time, tv = pcall(os.time)
    if ok_time and type(tv) == "number" then t = tv end
    local c = 0
    local ok_clock, cv = pcall(os.clock)
    if ok_clock and type(cv) == "number" then c = cv end
    local addr = tostring({})
    local salt = addr:match("0x%x+") or addr
    local raw = string.format("sess-%d-%s-%s", math.floor(t), tostring(c), tostring(salt))
    return (raw:gsub("[^%w%._%-]", "-"))
end

-- ===========================================================================
-- Session state (one Lua state, owned by the guard): _expected_seq, _halted and the spent table.
-- ===========================================================================
local _state = {
    bundle_error = _bundle_error, bootstrap_error = nil, setup_error = nil,
    hello_written = false, terminal = false, terminal_reason = nil,
    poll_count = 0, started_wall = nil, last_activity_wall = nil, last_poll_clock = -1,
    nonce = nil, child_dir = nil, attempt_key = nil, runner_id = nil, runner_token = nil,
    build_id = nil, run_token = nil, run_label = nil, session_nonce = nil,
    gate_enabled = GATE_ENABLED, purpose = SESSION_PURPOSE,
    expected_seq = 1,
    halted = false, halt_reason = nil,
    spent = {},            -- [seq]=true, burned before a native call
    answered = {},         -- [seq]=true once a response file was written (or refused to be)
    used_keys = {}, used_deliveries = {},
    native_calls = 0, responses_written = 0, response_conflicts = 0,
    last_error = nil,
    session_auth = nil,    -- latched only after all checks pass
    lease_deadline = nil,  -- current authorization deadline (set at latch; only a valid renewal moves it later)
    renewals_accepted = 0, renewals_ignored = 0, renewals_last_ignored_reason = nil, last_renewal_poll_wall = nil,
    pending = nil,         -- a request deferred for readiness
    unresolved_call = false,
}
_guard.state = _state

local _instance = nil

local function request_name(seq) return REQUEST_PREFIX .. fmt_int(seq) .. REQUEST_SUFFIX end
local function response_name(seq) return RESPONSE_PREFIX .. fmt_int(seq) .. RESPONSE_SUFFIX end

local hook_status_entries = function() return {} end   -- replaced by the in-frame hook module
local function enc_status_text()
    local entries = {
        { "reason", tostring(_state.terminal_reason or _state.halt_reason or "") },
        { "last_sequence", _state.expected_seq - 1 },
        { "halted", _state.halted == true },
        { "terminal", _state.terminal == true },
        { "call_issued_unresolved", _state.unresolved_call == true },
        { "lease_deadline", _state.lease_deadline },
        { "renewals_accepted", _state.renewals_accepted },
        { "renewals_ignored", _state.renewals_ignored },
        { "renewals_last_ignored_reason", _state.renewals_last_ignored_reason },
    }
    for _, e in ipairs(hook_status_entries()) do entries[#entries + 1] = e end
    return encode_entries(entries)
end

-- Terminal or halt status for Python. Overwrites (best effort); never raises.
local function write_status()
    if _state.child_dir == nil then return end
    pcall(function()
        local f = io.open(_state.child_dir .. STATUS_FILENAME, "w")
        if f == nil then return end
        f:write(enc_status_text())
        f:close()
    end)
end

local function halt(reason)
    if not _state.halted then
        _state.halted = true
        _state.halt_reason = reason
    end
    write_status()
end

local function go_terminal(reason)
    _state.terminal = true
    _state.terminal_reason = _state.terminal_reason or reason
    write_status()
end

local BOOTSTRAP_SPEC = {
    allowed = {
        protocol_version = true, purpose = true, nonce = true, attempt_key = true,
        runner_id = true, build_id = true, run_label = true, session_nonce = true, role = true,
    },
    required = { "protocol_version", "purpose", "nonce", "attempt_key", "runner_id",
                 "build_id", "run_label", "session_nonce" },
    strings = { purpose = true, nonce = true, attempt_key = true, runner_id = true,
                build_id = true, run_label = true, session_nonce = true },
    integers = { protocol_version = true },
    booleans = {},
}

local function valid_nonce(s)
    if not canonical.is_ascii_string(s) then return false end
    local n = #s
    if n < NONCE_MIN_LEN or n > NONCE_MAX_LEN then return false end
    return s:match("^[%w%._%-]+$") ~= nil
end

local function precheck_flat_ascii_text(text)
    local n = #text
    local depth, in_string, seen_open, first_nonspace = 0, false, false, nil
    local keys, cur_key_chars, pending_string = {}, nil, nil
    for i = 1, n do
        local b = string.byte(text, i)
        if in_string then
            if b == 0x5C then return false, "backslash escape refused (no escapes)"
            elseif b == 0x22 then
                in_string = false
                if cur_key_chars then pending_string = table.concat(cur_key_chars); cur_key_chars = nil end
            else
                if b < 0x20 or b > 0x7E then return false, "non-ASCII or control byte inside string" end
                if cur_key_chars then cur_key_chars[#cur_key_chars + 1] = string.char(b) end
            end
        else
            if b == 0x09 or b == 0x0A or b == 0x0D or b == 0x20 then
            elseif b < 0x20 or b > 0x7E then return false, "non-ASCII or control byte in structure"
            else
                if first_nonspace == nil then
                    first_nonspace = b
                    if b ~= 0x7B then return false, "top level is not a JSON object" end
                end
                if b == 0x22 then
                    in_string = true
                    if depth == 1 then cur_key_chars = {} end
                elseif b == 0x7B then
                    depth = depth + 1
                    if depth > 1 then return false, "nested object refused (flat only)" end
                    seen_open = true
                elseif b == 0x7D then
                    depth = depth - 1
                    if depth < 0 then return false, "unbalanced '}'" end
                elseif b == 0x5B or b == 0x5D then return false, "array refused (flat only)"
                elseif b == 0x3A then
                    if depth == 1 and pending_string ~= nil then
                        if keys[pending_string] then return false, "duplicate key: " .. pending_string end
                        keys[pending_string] = true
                        pending_string = nil
                    end
                else
                    pending_string = nil
                end
            end
        end
    end
    if in_string then return false, "unterminated string literal" end
    if depth ~= 0 or not seen_open then return false, "unbalanced object braces" end
    return true, nil
end

local function decode_bootstrap(text, spec)
    local pok, perr = precheck_flat_ascii_text(text)
    if not pok then return nil, "precheck: " .. tostring(perr) end
    if type(json) ~= "table" or type(json.load_string) ~= "function" then return nil, "json.load_string unavailable" end
    local dok, decoded = pcall(json.load_string, text)
    if not dok then return nil, "json.load_string raised: " .. tostring(decoded) end
    if decoded == nil then return nil, "json.load_string returned nil (invalid JSON)" end
    local gok, gerr = canonical.check_flat_ascii(decoded, spec)
    if not gok then return nil, "grammar: " .. tostring(gerr) end
    return decoded, nil
end

local function fail_terminal(reason)
    _state.terminal = true
    _state.terminal_reason = reason
    _state.setup_error = _state.setup_error or reason
    write_status()
    return false
end

local function do_setup()
    if canonical == nil or validator == nil then
        return fail_terminal("bundle unavailable: " .. tostring(_bundle_error))
    end
    local text, rerr = read_capped(BOOTSTRAP_PATH)
    if text == nil then
        _state.bootstrap_error = rerr or "bootstrap absent/empty"
        return fail_terminal("bootstrap not readable: " .. tostring(_state.bootstrap_error))
    end
    local boot, derr = decode_bootstrap(text, BOOTSTRAP_SPEC)
    if boot == nil then
        _state.bootstrap_error = derr
        return fail_terminal("bootstrap invalid: " .. tostring(derr))
    end
    if boot.protocol_version ~= PROTOCOL_VERSION then return fail_terminal("bootstrap protocol_version mismatch") end
    if boot.purpose ~= SESSION_PURPOSE then return fail_terminal("bootstrap purpose is not the session-grant purpose")
        end
    if not valid_nonce(boot.nonce) then return fail_terminal("bootstrap nonce is not a valid bounded ASCII token") end
    _state.nonce = boot.nonce
    _state.child_dir = CHILD_PREFIX .. boot.nonce .. "/"
    _state.attempt_key = boot.attempt_key
    _state.runner_id = boot.runner_id
    _state.build_id = boot.build_id
    _state.run_label = boot.run_label
    _state.session_nonce = boot.session_nonce
    _state.runner_token = mint_runner_token()
    if not canonical.is_ascii_field(_state.runner_token) then
        return fail_terminal("minted runner_token is not a valid ASCII field")
    end
    local env, eerr = canonical.build_run_envelope(
        _state.run_label, _state.runner_id, _state.runner_token, _state.build_id)
    if env == nil then return fail_terminal("run_token derivation failed: " .. tostring(eerr)) end
    _state.run_token = env
    local inst, ierr = validator.new({
        run_token = _state.run_token, runner_id = _state.runner_id,
        runner_token = _state.runner_token, build_id = _state.build_id,
    })
    if inst == nil then return fail_terminal("validator.new refused: " .. tostring(ierr)) end
    _instance = inst
    local hello_text = encode_entries({
        { "kind", HELLO_KIND }, { "protocol_version", HELLO_DRY_PROTOCOL_VERSION },
        { "role", HELLO_ROLE }, { "runner_id", _state.runner_id },
        { "runner_token", _state.runner_token }, { "build_id", _state.build_id },
        { "run_token", _state.run_token }, { "attempt_key", _state.attempt_key },
        { "nonce", _state.nonce },
        { "sequence", 1 }, { "observations", { __json = "[]" } },
        { "purpose", SESSION_PURPOSE }, { "native_performed", false },
    })
    local wok, werr = write_new(_state.child_dir .. HELLO_FILENAME, hello_text)
    if not wok then return fail_terminal("hello write failed: " .. tostring(werr)) end
    _state.hello_written = true
    return true
end

-- ===========================================================================
-- In-frame weapon executor. re.on_frame runs outside the engine's managed frame, so a 1 to 0 release there destroys
-- objects immediately (a weapon crash followed about 21 s after acquireItem). The weapon native sequence therefore
-- runs only inside the post callback of an sdk.hook on a managed method the game itself calls every frame.
-- on_frame sets a plain-data pending record; the hook takes it, runs the whole sequence, stores only plain values
-- (bool, int, string) in _hook.result and returns retval unchanged. We never call the hooked method ourselves.
-- ===========================================================================
local _hook = { pending = nil, busy = false, result = nil, entries = {}, method_name = nil, primary = nil,
                attempts = 0, install_error = nil, last_status_clock = nil }
do   -- scope: keeps the main chunk under Lua's 200-local limit
local HOOK_CANDIDATES = {
    -- app.WeaponManager.update resolves (td:get_method also returns inherited and non-engine methods) but does not
    -- tick at the title screen or in the Shelter. The engine ticks via.Behavior components named
    -- app.<X>ManagerBehavior; only methods declared on the candidate type are hooked (see install_hooks).
    { "app.WeaponManagerBehavior", "lateUpdate" },
    { "app.WeaponManagerBehavior", "update" },
    { "app.InventoryManagerBehavior", "lateUpdate" },
    { "app.InventoryManagerBehavior", "update" },
    { "app.ItemManagerBehavior", "lateUpdate" },
    { "app.GuiManagerBehavior", "lateUpdate" },
    { "app.GuiManagerBehavior", "update" },
    { "app.HudManagerBehavior", "lateUpdate" },
    { "app.GuiControllerBehavior", "lateUpdate" },
    { "app.WeaponManager", "update" },
}
local HOOK_TICK_PROBE = false            -- hook all resolving candidates and write ticks/s to the status file every 5 s
local HOOK_MAX_INSTALLED = 3             -- non-probe: at most this many resolving candidates are hooked
local HOOK_LIVE_WINDOW = 1.0             -- an entry is live if it ticked within this many seconds ...
local HOOK_LIVE_MIN_RATE = 10            -- ... and its measured rate is at least this many ticks/s
local HOOK_TIMEOUT_SECONDS = 10.0        -- pending record not taken by the hook within this -> no-call refusal
local HOOK_STATUS_PERIOD = 5.0
_hook.probe, _hook.timeout, _hook.status_period = HOOK_TICK_PROBE, HOOK_TIMEOUT_SECONDS, HOOK_STATUS_PERIOD
_hook.live_window, _hook.live_min_rate, _hook.skips = HOOK_LIVE_WINDOW, HOOK_LIVE_MIN_RATE, {}
-- Reward gate (autorun pragmata_ap/reward_gate.lua): our own deliveries never run inside a vanilla-reward
-- suppression window, so any open (stale) window is cleared right before each native delivery (counted as
-- stale_window_cleared). No-op when the gate is absent. A field on _hook, to avoid a new main-chunk local.
_hook.clear_reward_windows = function()
    local g = rawget(_G, "__PRAGMATA_AP_REWARD_GATE_V1__")
    if type(g) == "table" and type(g.clear_windows) == "function" then pcall(g.clear_windows, "delivery") end
end

local function hook_count(entry)
    entry.n = entry.n + 1
    local t = now_clock()
    entry.last = t
    if entry.win == nil then entry.win = t end
    local el = t - entry.win
    if el >= 1.0 then entry.rate = math.floor(entry.n / el + 0.5); entry.n = 0; entry.win = t end
end

local function hook_is_live(e, now)
    return e.last ~= nil and (now - e.last) <= _hook.live_window and (e.rate or 0) >= _hook.live_min_rate
end

-- Highest-priority live entry (entries are stored in HOOK_CANDIDATES priority order), else nil.
local function hook_best_live(now)
    for _, e in ipairs(_hook.entries) do
        if hook_is_live(e, now) then return e end
    end
    return nil
end

-- Best measured rate over all hooked entries (used when no entry executed).
local function hook_rate()
    local best = 0
    for _, e in ipairs(_hook.entries) do
        if (e.rate or 0) > best then best = e.rate end
    end
    return math.floor(best)
end

-- Runs inside the hook. Plain values only; objects made here die here and are never stored.
local function run_weapon_record(rec, res)
    local wid = rec.id
    if rec.plan == "unlock_only" then
        res.unlock = weapon_unlock_after_acquire(wid)
        return
    end
    local swap = rec.plan == "acquire_swap"
    local inv = singleton(T_INVENTORY)
    local am, mwhy = find_verified_method(T_INVENTORY, ACQUIRE_ITEM_NAME, "System.Void", ACQUIRE_ITEM_PARAM_TYPES)
    if inv == nil or am == nil then
        res.unavailable = "acquireItem verification failed: " .. tostring(mwhy or "InventoryManager unavailable")
        return
    end
    local info, iwhy, wbullets, acq = build_weapon_info(wid)
    res.bullets = wbullets
    if info == nil or acq == nil then
        res.unavailable = "AcquisitionItemInfo construction not verified: " .. tostring(iwhy)
        return
    end
    res.t_call = now_clock()
    res.issued, res.returned, res.err = issue_acquire_item_call(am, inv, acq, wid)
    info, acq = nil, nil
    if res.returned ~= true then return end
    res.present_after = read_weapon_present(inv, wid)
    if swap then return end   -- the player decides asynchronously: read-only poll off-frame, then one in-frame unlock
    if res.present_after == true then
        res.found_bit = read_weapon_owned(wid)
        local okf, uf = pcall(weapon_unlock_after_acquire, wid)
        res.unlock = okf and uf or { weapon_unlock_result = "unlock_faulted" }
    end
end

local function hook_execute(entry)
    local h = _hook
    if h.busy or h.pending == nil then return end
    if hook_best_live(now_clock()) ~= entry then return end   -- only the highest-priority live entry executes
    local rec = h.pending
    h.pending = nil
    h.busy = true
    h.method_name, h.primary = entry.name, entry
    local res = { seq = rec.seq, id = rec.id, plan = rec.plan, method = entry.name, rate = math.floor(entry.rate or 0) }
    pcall(h.clear_reward_windows)
    local ok, err = pcall(run_weapon_record, rec, res)
    if not ok then res.fault = true; res.fault_msg = string.sub(tostring(err), 1, 200) end
    h.busy = false
    h.result = res
end

local function make_hook_post(entry)
    return function(retval)
        pcall(hook_count, entry)
        if _hook.pending ~= nil then pcall(hook_execute, entry) end
        return retval
    end
end

local function hook_declaring_type(m)
    local ok, v = pcall(function() return m:get_declaring_type():get_full_name() end)
    if ok and type(v) == "string" and v ~= "" then return v end
    return nil
end

local function hook_method_address(m)
    for _, fname in ipairs({ "get_function_address", "get_address" }) do
        local ok, v = pcall(function() return m[fname](m) end)
        if ok and type(v) == "number" then return v end
    end
    return nil
end

local function install_hooks()
    local sdk = get_sdk()
    if sdk == nil or type(sdk.hook) ~= "function" then _hook.install_error = "sdk.hook unavailable"; return end
    local hooked, skips = {}, {}
    for _, cand in ipairs(HOOK_CANDIDATES) do
        if not HOOK_TICK_PROBE and #_hook.entries >= HOOK_MAX_INSTALLED then break end
        local label = cand[1] .. "." .. cand[2]
        local m, why = find_verified_method(cand[1], cand[2], "System.Void", {})
        if m == nil then
            skips[#skips + 1] = label .. ": " .. tostring(why)
        else
            local decl = hook_declaring_type(m)
            local addr = hook_method_address(m)
            local dup = false
            for _, hm in ipairs(hooked) do
                if rawequal(hm.m, m) or (addr ~= nil and hm.addr == addr) then dup = true end
            end
            if decl == nil then
                skips[#skips + 1] = label .. ": declaring type unreadable"
            elseif decl ~= cand[1] then
                skips[#skips + 1] = label .. ": declared on " .. decl .. " (inherited)"
            elseif dup then
                skips[#skips + 1] = label .. ": same method already hooked"
            else
                local entry = { name = label, n = 0, rate = 0 }
                if pcall(sdk.hook, m, nil, make_hook_post(entry)) then
                    hooked[#hooked + 1] = { m = m, addr = addr }
                    _hook.entries[#_hook.entries + 1] = entry
                    if _hook.method_name == nil then _hook.method_name = label end
                else
                    skips[#skips + 1] = label .. ": sdk.hook failed"
                end
            end
        end
    end
    _hook.skips = skips
    if #_hook.entries == 0 and _hook.install_error == nil then _hook.install_error = "no hook candidate resolved" end
end
_hook.install, _hook.rate = install_hooks, hook_rate
pcall(install_hooks)

hook_status_entries = function()
    local out = {}
    if HOOK_TICK_PROBE then
        local names = {}
        for i, e in ipairs(_hook.entries) do
            out[#out + 1] = { "hook_probe_" .. tostring(i), e.name }
            out[#out + 1] = { "hook_ticks_per_s_" .. tostring(i), math.floor(e.rate or 0) }
            names[#names + 1] = e.name
        end
        out[#out + 1] = { "hook_entries", table.concat(names, ",") }
        out[#out + 1] = { "hook_skips", table.concat(_hook.skips or {}, "; ") }
    end
    return out
end
end   -- do (in-frame hook module)

-- ===========================================================================
-- Session authorization (file intake, latched on first read, sticky afterwards).
-- Fields: authorizes_native (true), purpose, session_nonce, run_token, not_valid_after, max_sequence.
-- Local file consistency is not authenticated consent.
-- ===========================================================================
local AUTH_FIELDS = { "authorizes_native", "purpose", "session_nonce", "run_token",
                      "not_valid_after", "max_sequence", "idle_timeout_seconds",
                      "families_key" }

-- Parses and compares only; never latches (latching happens after every check passes).
local function read_session_authorization()
    local text, rerr = read_capped(_state.child_dir .. SESSION_AUTH_FILENAME)
    if text == nil then
        if rerr ~= nil then return nil, "session auth read: " .. rerr end
        return nil, "no session authorization presented"
    end
    local d, derr = decode_json_object(text)
    if d == nil then return nil, "session auth decode: " .. tostring(derr) end
    if type(d.authorizes_native) ~= "boolean" then return nil, "authorizes_native must be a strict boolean" end
    for _, k in ipairs({ "purpose", "session_nonce", "run_token" }) do
        if not is_nonempty_string(d[k]) then return nil, k .. " must be a non-empty string" end
    end
    for _, k in ipairs({ "not_valid_after", "max_sequence" }) do
        if type(d[k]) ~= "number" then return nil, k .. " must be a number" end
    end
    if d.idle_timeout_seconds ~= nil then
        local v = d.idle_timeout_seconds
        if not (is_finite_number(v) and v > 0 and v <= SESSION_MAX_SECONDS) then
            return nil, "idle_timeout_seconds must be a finite number in (0, session lifetime]"
        end
    end
    local fam_set, fam_names = { proven = true }, { "proven" }
    if d.authorized_families ~= nil then
        local af = d.authorized_families
        if type(af) ~= "table" then return nil, "authorized_families must be an array of family names" end
        fam_set, fam_names = {}, {}
        for _, name in ipairs(af) do
            if type(name) ~= "string" or validator == nil or validator.KNOWN_FAMILIES[name] ~= true then
                return nil, "authorized_families contains an unknown family"
            end
            if not fam_set[name] then fam_set[name] = true; fam_names[#fam_names + 1] = name end
        end
        -- The bound is the number of known families, so a session may authorize all of them.
        if #fam_names == 0 then return nil, "authorized_families must be non-empty" end
        local known_n = 0
        -- validator non-nil: checked per name above
        for _ in pairs(validator.KNOWN_FAMILIES) do known_n = known_n + 1 end
        if #fam_names > known_n then return nil, "authorized_families has more entries than known families" end
        table.sort(fam_names)
    end
    -- The bridge may also write native_popup_families and native_first_get_families; they are ignored here.
    local rec = {}
    for _, k in ipairs(AUTH_FIELDS) do rec[k] = d[k] end
    rec.families_key = table.concat(fam_names, ",")
    rec.families = fam_set
    if _state.session_auth ~= nil then
        for _, k in ipairs(AUTH_FIELDS) do
            -- not_valid_after is the only renewable field (lease); see renew_lease_from
            if k ~= "not_valid_after" and _state.session_auth[k] ~= rec[k] then
                return nil, "session authorization changed after first use (" .. k .. "); refusing"
            end
        end
    end
    return rec, nil
end

local function record_renewal_ignored(reason)
    _state.renewals_ignored = _state.renewals_ignored + 1
    if _state.renewals_last_ignored_reason ~= reason then
        _state.renewals_last_ignored_reason = reason
        write_status()
    end
end

-- Lease renewal. `auth` is a freshly read record from read_session_authorization, which has already proven that
-- every field except not_valid_after equals the latched authorization. A renewal is accepted only if its deadline
-- is finite, strictly later than the current lease, in the future and within AUTH_MAX_WINDOW_SECONDS of now.
-- Returns true (accepted), false + reason (ignored) or nil (unchanged).
local function renew_lease_from(auth, now)
    local cur = _state.lease_deadline
    local nva = auth.not_valid_after
    if _state.session_auth == nil or cur == nil then return false, "no latched authorization to renew" end
    if not is_finite_number(nva) then return false, "renewal deadline is not a finite number" end
    if not is_finite_number(now) then return false, "current time unknown or non-finite" end
    if nva == cur then return nil end
    if nva < cur then return false, "renewal deadline is not later than the current lease" end
    if nva <= now then return false, "renewal deadline is already in the past" end
    if (nva - now) > AUTH_MAX_WINDOW_SECONDS then return false, "renewal deadline exceeds the bounded window" end
    _state.lease_deadline = nva
    _state.session_auth.not_valid_after = nva
    _state.renewals_accepted = _state.renewals_accepted + 1
    _state.last_activity_wall = now      -- the Python side is alive: counts as activity for the idle timeout
    return true
end

local function check_session_authorization(sequence)
    local auth, aerr = read_session_authorization()
    if auth == nil then return false, aerr end
    if auth.authorizes_native ~= true then return false, "authorizes_native must be strict true" end
    if auth.purpose ~= SESSION_PURPOSE then return false, "authorization purpose is not the session-grant purpose" end
    if auth.session_nonce ~= _state.session_nonce then
        return false, "authorization session_nonce does not match the current session (stale/foreign)"
    end
    if auth.run_token ~= _state.run_token then
        return false, "authorization run_token does not match this run envelope"
    end
    if not is_finite_number(auth.not_valid_after) then return false, "no finite bounded deadline (not_valid_after)" end
    local now = now_wall()
    if not is_finite_number(now) then return false, "current time unknown or non-finite" end
    if now > auth.not_valid_after then return false,
        "session authorization has expired (not_valid_after is in the past)" end
    if (auth.not_valid_after - now) > AUTH_MAX_WINDOW_SECONDS then
        return false, "session authorization lifetime exceeds the bounded window"
    end
    if not (canonical.is_strict_integer(auth.max_sequence) and auth.max_sequence >= 1
            and auth.max_sequence <= MAX_SEQUENCE_HARD) then
        return false, "max_sequence must be a strict integer in [1," .. tostring(MAX_SEQUENCE_HARD) .. "]"
    end
    if sequence > auth.max_sequence then
        return false, "sequence exceeds the authorized max_sequence"
    end
    if _state.session_auth == nil then
        _state.session_auth = auth          -- latch: all checks passed
        _state.lease_deadline = auth.not_valid_after
    else
        -- A fresh read may carry a renewed deadline (accepted only by the strict renewal rule); the request is judged
        -- against the earlier of the file deadline and the current lease.
        local accepted, why = renew_lease_from(auth, now)
        if accepted == true then write_status() elseif accepted == false then record_renewal_ignored(why) end
        if now > _state.lease_deadline then return false, "session lease has expired (not_valid_after is in the past)"
            end
    end
    return true, nil
end

-- ===========================================================================
-- The native path: structurally unreachable while GATE_ENABLED is false.
-- Returns a facts table. Sets facts.ambiguous = true when a call was issued but the expected delta was not
-- observed (the caller halts the session).
-- ===========================================================================
local function perform_session_native(req)
    local facts = {
        call_issued = false, call_returned = false, observed_delta = false,
        ambiguous = false, blocker = nil,
    }
    if GATE_ENABLED ~= true then
        facts.blocker = "native grant path is DISABLED (GATE_ENABLED=false); refusing unconditionally"
        return facts
    end
    if not is_table(req) then facts.blocker = "no request context presented"; return facts end
    local supplied = req.descriptor
    local dok, derr = validator.validate_descriptor(supplied)
    if not dok then facts.blocker = "descriptor refused: " .. tostring(derr); return facts end
    local descriptor = validator.descriptor_for_item(supplied.ap_item_id)

    -- Session authorization, re-checked before every call (nonce, run_token, deadline, max_sequence).
    local auth_ok, auth_why = check_session_authorization(req.sequence)
    if not auth_ok then facts.blocker = "session authorization refused: " .. tostring(auth_why); return facts end
    -- Family gate: an unauthorized family is a REFUSAL (no native call, not ambiguous).
    local fam_auth = _state.session_auth
    if fam_auth == nil or type(fam_auth.families) ~= "table"
        or fam_auth.families[validator.family_of(descriptor)] ~= true then
        facts.blocker = "grant family " .. tostring(validator.family_of(descriptor))
            .. " is not authorized for this session; refusing"
        return facts
    end
    if req.native_requested ~= true then
        facts.blocker = "request is a preparation handshake (native_requested=false); no native call"
        return facts
    end
    local inv = singleton(T_INVENTORY)
    if inv == nil then facts.blocker = "InventoryManager singleton unavailable; refusing"; return facts end
    pcall(_hook.clear_reward_windows)   -- no suppression window may be open while we deliver

    -- Readiness must hold on two different frames (poll counts); otherwise defer (no call).
    local ready = req.ready or {}
    local ok1, why1, f1 = read_readiness(inv, descriptor)
    if not ok1 then
        ready.poll, ready.scene_id = nil, nil
        facts.deferred = true
        facts.blocker = "not ready: " .. tostring(why1)
        return facts
    end
    if ready.poll == nil then
        ready.poll, ready.scene_id = _state.poll_count, f1.scene_id
        facts.deferred = true
        facts.blocker = "not ready: awaiting a second ready observation on a later frame"
        return facts
    end
    if ready.poll == _state.poll_count then
        facts.deferred = true
        facts.blocker = "not ready: awaiting a second ready observation on a later frame"
        return facts
    end
    local f2 = f1
    if ready.scene_id ~= f2.scene_id then
        ready.poll, ready.scene_id = _state.poll_count, f1.scene_id
        facts.deferred = true
        facts.blocker = "not ready: scene identity changed across observations"
        return facts
    end
    if validator.kind_of(descriptor) == "capacity_item" then
        -- Capacity items (see Capacity items above): acquireInventoryItem(src, 1, nil), _Level read-back.
        facts.grant_kind = "capacity_item"
        local src, cap = descriptor.inventory_resource_id, validator.capacity_of(descriptor)
        local l0, sq0 = f2.capacity_level, f2.capacity_src_qty
        facts.capacity_perk_id, facts.capacity_level_before, facts.capacity_src_qty_before = cap.perk, l0, sq0
        -- Redelivery guard: Python writes capacity_floor_<seq>.json before req_<seq>.json only when this receipt
        -- already has a DELIVERED row (min_level is the post-delivery level it recorded). A level already >= min_level
        -- gives already_present and no call (under-delivery is preferred over a permanent double +1). An absent file
        -- means first delivery; a present but unreadable or non-matching file refuses (no call).
        local ftext, ferr = read_capped(_state.child_dir .. "capacity_floor_" .. fmt_int(req.sequence) .. ".json")
        if ftext ~= nil or ferr ~= nil then
            local fl, fwhy = nil, ferr
            if ftext ~= nil then fl, fwhy = decode_json_object(ftext) end
            if fl ~= nil and not (fl.role == "capacity_floor" and fl.sequence == req.sequence
                    and fl.grant_delivery_id == req.grant_delivery_id and fl.perk_id == cap.perk
                    and type(fl.min_level) == "number" and fl.min_level == math.floor(fl.min_level)
                    and fl.min_level >= 1 and fl.min_level <= 1000000) then
                fl, fwhy = nil, "guard record does not match this request"
            end
            if fl == nil then
                facts.capacity_result = "capacity_unavailable"
                facts.blocker = "capacity redelivery guard unverified (" .. tostring(fwhy) .. "); no native call"
                return facts
            end
            facts.capacity_floor = fl.min_level
            if l0 >= fl.min_level then
                facts.capacity_result = "already_present"
                facts.blocker = "capacity perk level " .. fmt_int(l0) .. " >= recorded post-delivery level "
                    .. fmt_int(fl.min_level) .. " (already_present); no native call"
                return facts
            end
        end
        if sq0 ~= 0 then
            facts.capacity_result = "capacity_unavailable"
            facts.blocker = "capacity source quantity " .. fmt_int(sq0)
                .. " is not 0 (the conversion converts all held units: count unverified); no native call"
            return facts
        end
        local cm, cwhy = find_verified_method(T_INVENTORY, "acquireInventoryItem", "System.Void",
            { "System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions" })
        if cm == nil or type(cm.call) ~= "function" then
            facts.capacity_result = "capacity_unavailable"
            facts.blocker = "acquireInventoryItem signature verification failed: " .. tostring(cwhy)
                .. "; refusing (no call)"
            return facts
        end
        if cap.dstn > 0 then
            local rd, dq = read_inventory_readable_and_quantity(inv, { inventory_resource_id = cap.dst })
            if rd and type(dq) == "number" then facts.capacity_dst_before = dq end
        end
        if _state.spent[req.sequence] == true then
            facts.blocker = "sequence already spent; no repeated native attempt"
            return facts
        end
        _state.spent[req.sequence] = true          -- burn before the native call
        pcall(function() rawset(_G, AP_GRANT_FLAG_KEY, { capacity_id = src, t = os.clock() }) end)
        local cok, cerr = pcall(function() return cm:call(inv, src, 1, nil) end)
        pcall(rawset, _G, AP_GRANT_FLAG_KEY, nil)
        facts.call_issued, facts.call_returned = true, cok
        _state.native_calls = _state.native_calls + 1
        facts.ambiguous = true                     -- until _Level reads exactly before+1
        if not cok then
            facts.capacity_result = "unconfirmed"
            facts.blocker = "acquireInventoryItem faulted after issuance (uncertain outcome): " .. tostring(cerr)
            return facts
        end
        facts.before_qty = l0
        facts.postcheck = { capacity_perk = cap.perk, level_before = l0, src = src, dst = cap.dst, dstn = cap.dstn,
                            until_poll = _state.poll_count + PERK_POSTCHECK_POLLS }
        return facts
    end
    if validator.kind_of(descriptor) == "mod_acquire" then
        facts.grant_kind = "mod_acquire"
        local mid = descriptor.inventory_resource_id
        if f2.mod_owned == true then
            facts.mod_result = "already_owned"
            facts.blocker = "mod " .. fmt_int(mid) .. " already owned (already_owned); no native call"
            return facts
        end
        local gok, gwhy = mod_gate_check(facts, f2.scene_id)
        if not gok then
            facts.deferred = true
            facts.blocker = "not ready: " .. tostring(gwhy)
            return facts
        end
        local mm, mwhy = find_verified_method(T_INVENTORY, MOD_METHOD_NAME, T_PERK_INFO, MOD_EXPECT_PARAM_TYPES)
        if mm == nil then
            facts.mod_result = "mod_unavailable"
            facts.blocker = "acquirePerk signature verification failed: " .. tostring(mwhy) .. "; refusing (no call)"
            return facts
        end
        local info, iwhy = build_mod_info(mid, facts)
        if info == nil then
            facts.mod_result = "mod_unavailable"
            facts.blocker = "PerkItemInfo construction not verified: " .. tostring(iwhy) .. "; refusing (no call)"
            return facts
        end
        if _state.spent[req.sequence] == true then
            facts.blocker = "sequence already spent; no repeated native attempt"
            return facts
        end
        _state.spent[req.sequence] = true          -- burn before the native call
        local issued, returned, call_err = issue_mod_call(mm, inv, info, mid)
        facts.call_issued, facts.call_returned = issued, returned
        if not issued then facts.blocker = "native call was not issued: " .. tostring(call_err); return facts end
        _state.native_calls = _state.native_calls + 1
        facts.ambiguous = true                     -- until the passive skill list contains the mod
        if not returned then
            facts.mod_result = "unconfirmed"
            facts.blocker = "acquirePerk faulted after issuance (uncertain outcome): " .. tostring(call_err)
            return facts
        end
        facts.before_qty = 0
        facts.postcheck = { mod_id = mid, until_poll = _state.poll_count + MOD_POSTCHECK_POLLS }
        return facts
    end
    if validator.kind_of(descriptor) == "weapon_acquire" then
        facts.grant_kind = "weapon_acquire"
        local wid = descriptor.inventory_resource_id
        local wclass = (GADGET_WEAPONS[wid] == true) and "gadget" or "primary_like"
        facts.weapon_class = wclass
        local gok, gwhy = weapon_preconditions_check(facts, f2.scene_id, f2.shelter == true)
        if not gok then
            facts.deferred = true
            facts.blocker = "not ready: " .. tostring(gwhy)
            return facts
        end
        -- Plan: acquire only for a gadget weapon not yet owned (unit bit 0x80 clear), verifiably absent from the gadget
        -- list and with a verified vacant gadget slot; everything else is unlock-only. In the Shelter only the unlock
        -- runs ("unlocked_printable"; the weapon is listed in the Unit Printer).
        local present = nil
        if wclass == "gadget" and f2.shelter ~= true then present = read_weapon_present(inv, wid) end
        facts.weapon_present_before = present        -- diagnostic (nil = unverified / not a gadget / Shelter)
        local plan = "unlock_only"
        facts.weapon_slot_state = (f2.shelter == true) and "shelter_unlock_only" or "n/a"
        if wclass == "gadget" and f2.shelter ~= true and f2.weapon_owned ~= true and present == false then
            local vac = read_vacant_gadget_slot(inv, wid)
            facts.weapon_slot_state = (vac == true) and "vacant" or ((vac == false) and "none" or "unverified")
            if vac == true then plan = "acquire" elseif vac == false then plan = "acquire_swap" end
        end
        facts.weapon_plan = plan
        if plan == "unlock_only" then
            local unlocked = read_weapon_unlocked(wid)
            if unlocked == true then
                facts.weapon_result = "already_owned"
                facts.blocker = "weapon " .. fmt_int(wid) .. " already unlocked (already_owned); no native call"
                return facts
            end
            if unlocked == nil then
                facts.weapon_result = "weapon_unavailable"
                facts.blocker = "isUnlockWeapon / unlockWeapon verification failed; refusing (no call)"
                return facts
            end
            local sok, swhy = weapon_spacing_check(facts)
            if not sok then
                facts.deferred = true
                facts.blocker = "not ready: " .. tostring(swhy)
                return facts
            end
            if _state.spent[req.sequence] == true then
                facts.blocker = "sequence already spent; no repeated native attempt"
                return facts
            end
            _state.spent[req.sequence] = true          -- burn before the native call
            _settle.last_weapon_call = now_clock()
            facts.inframe = { kind = "weapon", id = wid, plan = "unlock_only" }   -- executed by the in-frame hook
            return facts
        end
        local sok, swhy = weapon_spacing_check(facts)
        if not sok then
            facts.deferred = true
            facts.blocker = "not ready: " .. tostring(swhy)
            return facts
        end
        local am, mwhy = find_verified_method(T_INVENTORY, ACQUIRE_ITEM_NAME, "System.Void", ACQUIRE_ITEM_PARAM_TYPES)
        if am == nil then
            facts.weapon_result = "weapon_unavailable"
            facts.blocker = "acquireItem signature verification failed: " .. tostring(mwhy) .. "; refusing (no call)"
            return facts
        end
        if _state.spent[req.sequence] == true then
            facts.blocker = "sequence already spent; no repeated native attempt"
            return facts
        end
        _state.spent[req.sequence] = true          -- burn before the hand-off to the in-frame hook
        _settle.last_weapon_call = now_clock()
        facts.inframe = { kind = "weapon", id = wid, plan = plan }            -- acquire | acquire_swap, in-frame hook
        return facts
    end
    if validator.kind_of(descriptor) == "perk_unlock" then
        facts.grant_kind = "perk_unlock"
        local pid = descriptor.inventory_resource_id
        local swhy = validate_perk_signature_meta(read_perk_signature_meta())
        if swhy ~= nil then
            facts.blocker = "unlockPerk signature verification failed: " .. tostring(swhy) .. "; refusing (no call)"
            return facts
        end
        if f2.perk_unlocked == true then
            facts.perk_result = "already_owned"
            facts.blocker = "perk " .. fmt_int(pid) .. " already unlocked (already_owned); no native call"
            return facts
        end
        local enh = singleton(T_ENHANCE)
        if enh == nil then facts.blocker = "EnhanceManager singleton unavailable; refusing"; return facts end
        if _state.spent[req.sequence] == true then
            facts.blocker = "sequence already spent; no repeated native attempt"
            return facts
        end
        _state.spent[req.sequence] = true          -- burn before the native call
        local issued, returned, call_err = issue_perk_call(enh, pid)
        facts.call_issued, facts.call_returned = issued, returned
        if not issued then facts.blocker = "native call was not issued: " .. tostring(call_err); return facts end
        _state.native_calls = _state.native_calls + 1
        facts.ambiguous = true                     -- until _Unlock reads true
        if not returned then
            facts.perk_result = "unconfirmed"
            facts.blocker = "unlockPerk faulted after issuance (uncertain outcome): " .. tostring(call_err)
            return facts
        end
        facts.before_qty = 0
        facts.postcheck = { perk_id = pid, until_poll = _state.poll_count + PERK_POSTCHECK_POLLS }
        return facts
    end
    local before_qty = f2.quantity
    local mwhy = validate_call_signature_meta(read_call_signature_meta())
    if mwhy ~= nil then facts.blocker = "measured call signature metadata mismatch: "
        .. tostring(mwhy); return facts end

    -- Per-sequence latch: burn before the native call.
    if _state.spent[req.sequence] == true then
        facts.blocker = "sequence already spent; no repeated native attempt"
        return facts
    end
    _state.spent[req.sequence] = true

    local issued, returned, call_err = issue_single_native_call(inv, descriptor)
    facts.call_issued = issued
    facts.call_returned = returned
    if not issued then facts.blocker = "native call was not issued: " .. tostring(call_err); return facts end
    _state.native_calls = _state.native_calls + 1
    facts.ambiguous = true      -- until the exact delta is observed below
    if not returned then
        facts.blocker = "native call faulted after issuance (uncertain outcome): " .. tostring(call_err)
        return facts
    end
    local readable_after, after_qty = read_inventory_readable_and_quantity(inv, descriptor)
    if not readable_after or type(after_qty) ~= "number" then
        facts.blocker = "after-quantity unreadable (readback lost/ambiguous); no delta claim"
        return facts
    end
    facts.before_qty = before_qty
    facts.after_qty = after_qty
    facts.measured_delta = after_qty - before_qty
    if facts.measured_delta == descriptor.quantity then
        facts.observed_delta = true
        facts.ambiguous = false
    else
        facts.blocker = "measured inventory delta " .. tostring(facts.measured_delta)
            .. " does not equal the fixed target " .. tostring(descriptor.quantity)
            .. " (ambiguous); observed_delta withheld"
    end
    return facts
end

-- ===========================================================================
-- Response record (per sequence; never overwrites).
-- ===========================================================================
local function build_response_entries(d)
    local entries = {
        { "protocol_version", PROTOCOL_VERSION },
        { "purpose", SESSION_PURPOSE },
        { "role", RESPONSE_ROLE },
        { "accepted", d.accepted == true },
        { "attempt_key", d.attempt_key },
        { "run_token", _state.run_token },
        { "runner_id", _state.runner_id },
        { "runner_token", _state.runner_token },
        { "build_id", _state.build_id },
        { "sequence", d.sequence },
        { "grant_delivery_id", d.grant_delivery_id },
        { "descriptor", { __json = descriptor_json(d.descriptor) } },
        { "request_accepted", d.accepted == true },
        { "call_issued", d.call_issued == true },
        { "call_returned", d.call_returned == true },
        { "observed_delta", d.observed_delta == true },
        { "saved_persistence", false },
        { "native_performed", d.call_issued == true },
    }
    for _, k in ipairs({ "before_qty", "after_qty", "measured_delta", "weapon_bullets",
                         "weapon_settle_seconds", "weapon_ui_quiet_seconds", "weapon_scene_changes",
                             "weapon_scene_stable_seconds",
                         "weapon_pause_entries", "weapon_since_last_call_seconds", "weapon_hook_ticks_per_s",
                         "mod_factory_count", "mod_unit_item_bits", "mod_unit_perk_bits",
                         "capacity_perk_id", "capacity_level_before", "capacity_level_after", "capacity_src_qty_before",
                         "capacity_src_qty_after", "capacity_dst_before", "capacity_dst_after", "capacity_floor" }) do
        local v = d[k]
        if type(v) == "number" and v == math.floor(v) then entries[#entries + 1] = { k, v } end
    end
    for _, k in ipairs({ "grant_kind", "perk_result", "weapon_result", "weapon_plan", "weapon_class",
        "weapon_slot_state", "weapon_exec_context", "weapon_unlock_note", "mod_result", "mod_factory_count_type",
            "capacity_result" }) do
        if type(d[k]) == "string" then entries[#entries + 1] = { k, d[k] } end
    end
    for _, k in ipairs({ "weapon_present_before", "weapon_found_bit", "mod_count_set" }) do
        if type(d[k]) == "boolean" then entries[#entries + 1] = { k, d[k] } end
    end
    if type(d.unlock) == "table" then
        if type(d.unlock.weapon_unlock_result) == "string" then
            entries[#entries + 1] = { "weapon_unlock_result", d.unlock.weapon_unlock_result }
        end
        for _, k in ipairs({ "weapon_unlocked_before", "weapon_unlocked_after", "weapon_table_unlock_before",
                             "weapon_table_unlock_after", "weapon_unit_bit04" }) do
            if type(d.unlock[k]) == "boolean" then entries[#entries + 1] = { k, d.unlock[k] } end
        end
    end
    entries[#entries + 1] = { "request_id", type(d.request_id) == "string" and d.request_id or nil }
    entries[#entries + 1] = { "ack", (d.accepted == true and type(d.ack) == "string") and d.ack or nil }
    entries[#entries + 1] = { "reason", type(d.reason) == "string" and d.reason or nil }
    return entries
end

local function write_response(file_seq, d)
    local wpath = _state.child_dir .. response_name(file_seq)
    local wok, werr = write_new(wpath, encode_entries(build_response_entries(d)))
    _state.answered[file_seq] = true
    if not wok then
        if werr == "exists" then
            _state.response_conflicts = _state.response_conflicts + 1
            halt("response file already exists for sequence " .. fmt_int(file_seq) .. "; refusing to overwrite")
        else
            halt("response write failed: " .. tostring(werr))
        end
        return false
    end
    _state.responses_written = _state.responses_written + 1
    _state.last_activity_wall = now_wall()
    return true
end

-- ===========================================================================
-- Request decision. file_seq is the number in the file name req_<n>.json.
-- ===========================================================================
local function process_request(file_seq, req)
    local ok, reason, stage, reqid, seq, native_requested, delivery, att = _instance.validate_record(req)
    local d = {
        accepted = false, call_issued = false, call_returned = false, observed_delta = false,
        sequence = type(seq) == "number" and seq or (type(req.sequence) == "number" and req.sequence or file_seq),
        grant_delivery_id = type(delivery) == "number" and delivery
            or (type(req.grant_delivery_id) == "number" and req.grant_delivery_id or 0),
        attempt_key = type(att) == "string" and att or (type(req.attempt_key) == "string" and req.attempt_key or nil),
        request_id = reqid, descriptor = nil, reason = nil,
    }
    if ok then d.descriptor = validator.descriptor_for_item(req.descriptor.ap_item_id) end
    local function refuse(why, do_halt)
        d.reason = why
        if do_halt then halt(why) end
        write_response(file_seq, d)
    end

    -- Never overwrite a response: an existing resp_<n>.json halts before any native call.
    if file_exists(_state.child_dir .. response_name(file_seq)) then
        _state.answered[file_seq] = true
        _state.response_conflicts = _state.response_conflicts + 1
        halt("response file already exists for sequence " .. fmt_int(file_seq) .. "; refusing to overwrite")
        return
    end
    if not ok then return refuse("request refused (" .. tostring(stage) .. "): " .. tostring(reason), true) end
    -- Sequence discipline (strictly increasing, no replay, no gap).
    if seq < _state.expected_seq or _state.spent[seq] == true or _state.answered[seq] == true then
        return refuse("replayed sequence " .. fmt_int(seq) .. " (already consumed); session halted", true)
    end
    if seq ~= file_seq then
        return refuse("request file sequence " .. fmt_int(file_seq) .. " does not match record sequence "
            .. fmt_int(seq) .. "; session halted", true)
    end
    if _state.halted then
        return refuse("session halted (" .. tostring(_state.halt_reason) .. "); no native call", false)
    end
    if seq > _state.expected_seq then
        return refuse("sequence gap: expected " .. fmt_int(_state.expected_seq) .. " got " .. fmt_int(seq)
            .. "; session halted", true)
    end
    if _state.used_keys[att] == true or _state.used_deliveries[delivery] == true then
        return refuse("attempt_key or grant_delivery_id reused within the session; session halted", true)
    end
    _state.used_keys[att] = true
    _state.used_deliveries[delivery] = true
    _state.expected_seq = seq + 1                 -- sequence consumed from here on

    d.accepted = true
    d.ack = validator.canonical_ack(att, seq)
    if native_requested ~= true then
        d.reason = "preparation handshake accepted (native_requested=false); no native call"
        write_response(file_seq, d)
        return
    end
    _state.pending = {
        file_seq = file_seq, seq = seq, d = d, ready = {},
        deadline = (now_wall() or 0) + ((d.descriptor ~= nil and (validator.kind_of(d.descriptor) == "weapon_acquire"
            or validator.kind_of(d.descriptor) == "mod_acquire"))
            and WEAPON_READY_DEADLINE_SECONDS or READY_DEADLINE_SECONDS),
    }
end

-- Folds a plain-value in-frame hook result into nres (on_frame side; no native call here).
_hook.apply = function(nres, r)
    local wid = r.id
    nres.weapon_exec_context = "in_frame_hook:" .. tostring(r.method)
    nres.weapon_hook_ticks_per_s = r.rate or _hook.rate()
    nres.weapon_bullets = r.bullets
    if r.fault == true then
        nres.call_issued, nres.call_returned, nres.ambiguous = true, false, true   -- state unknown: conservative
        _state.native_calls = _state.native_calls + 1
        nres.weapon_result = "unconfirmed"
        nres.blocker = "in-frame weapon executor faulted (uncertain outcome): " .. tostring(r.fault_msg)
        return
    end
    if r.unavailable ~= nil then
        _settle.last_weapon_call = nil
        nres.weapon_result = "weapon_unavailable"
        nres.blocker = tostring(r.unavailable) .. "; refusing (no call)"
        return
    end
    if r.plan == "unlock_only" then
        local uf = r.unlock or { weapon_unlock_result = "unlock_unavailable" }
        nres.unlock = uf
        local ur = uf.weapon_unlock_result
        if ur == "unlock_unavailable" then
            _settle.last_weapon_call = nil
            nres.weapon_result = "weapon_unavailable"
            nres.blocker = "unlockWeapon verification failed; refusing (no call)"
            return
        elseif ur == "already_unlocked" then
            _settle.last_weapon_call = nil
            nres.weapon_result = "already_owned"
            nres.blocker = "weapon " .. fmt_int(wid) .. " already unlocked (already_owned); no native call"
            return
        end
        nres.call_issued = true                    -- unlocked / unlock_unconfirmed / unlock_faulted
        nres.call_returned = (ur ~= "unlock_faulted")
        _state.native_calls = _state.native_calls + 1
        if ur == "unlocked" then
            nres.before_qty, nres.after_qty, nres.measured_delta = 0, 1, 1
            nres.observed_delta, nres.ambiguous, nres.weapon_result = true, false, "unlocked_printable"
        else
            nres.ambiguous = true
            nres.weapon_result = "unconfirmed"
            nres.blocker = (ur == "unlock_faulted") and "unlockWeapon faulted after issuance (uncertain outcome)"
                or "unlockWeapon returned but isUnlockWeapon did not read true (unconfirmed)"
        end
        return
    end
    nres.call_issued, nres.call_returned = r.issued == true, r.returned == true
    if r.issued ~= true then nres.blocker = "native call was not issued: " .. tostring(r.err); return end
    _state.native_calls = _state.native_calls + 1
    nres.ambiguous = true                          -- until hasGadgetFromID reads true
    if r.returned ~= true then
        nres.weapon_result = "unconfirmed"
        nres.blocker = "acquireItem faulted after issuance (uncertain outcome): " .. tostring(r.err)
        return
    end
    nres.before_qty = 0
    if r.plan == "acquire_swap" then
        local t0 = r.t_call or now_clock()
        nres.postcheck = { weapon_id = wid, swap = true, until_clock = t0 + WEAPON_GATES.swap_decision, t0 = t0 }
        return
    end
    if r.present_after == true then
        nres.after_qty, nres.measured_delta = 1, 1
        nres.observed_delta, nres.ambiguous, nres.weapon_result = true, false, "acquired"
        nres.weapon_found_bit = r.found_bit
        nres.unlock = r.unlock or { weapon_unlock_result = "unlock_faulted" }
        if nres.unlock.weapon_unlock_result == "unlock_faulted" then nres.halt_after = true end
    else
        -- Not yet present at the in-hook read-back: poll the (read-only) presence for ~2 s; no unlock call off-frame.
        nres.postcheck = { weapon_id = wid, until_poll = _state.poll_count + WEAPON_POSTCHECK_POLLS }
    end
end

-- Runs (or re-runs) the native step for the pending request; defers while not ready.
local function resume_pending()
    local pend = _state.pending
    local d, seq = pend.d, pend.seq
    local nres
    if pend.post ~= nil then
        nres = pend.nres                           -- perk post-check in progress: no further call
    elseif pend.hook_wait then
        local r = _hook.result
        if r ~= nil and r.seq == seq then
            _hook.result = nil
            pend.hook_wait = nil
            nres = pend.nres
            if pend.unlock_followup then                -- acquire_swap resolved: fold the in-frame unlock only
                pend.unlock_followup, nres.postcheck = nil, nil
                nres.unlock = (r.fault ~= true and r.unlock) or { weapon_unlock_result = "unlock_faulted" }
                if nres.unlock.weapon_unlock_result == "unlock_faulted" then nres.halt_after = true end
            else
                _hook.apply(nres, r)
            end
            if nres.postcheck ~= nil then
                pend.post = nres.postcheck
                _state.unresolved_call = true
            end
        else
            local hp = _hook.pending
            if hp ~= nil and hp.seq == seq and pend.unlock_followup and (now_clock() - hp.t) > _hook.timeout then
                -- unlock never ran; the acquire stands
                _hook.pending, pend.unlock_followup, pend.hook_wait = nil, nil, nil
                nres = pend.nres
                nres.postcheck, nres.unlock = nil, { weapon_unlock_result = "unlock_unavailable" }
            elseif hp ~= nil and hp.seq == seq and (now_clock() - hp.t) > _hook.timeout then
                _hook.pending = nil
                _settle.last_weapon_call = nil
                _state.pending = nil
                local n0 = pend.nres
                d.grant_kind, d.weapon_plan, d.weapon_class, d.weapon_slot_state = n0.grant_kind, n0.weapon_plan,
                    n0.weapon_class, n0.weapon_slot_state
                d.weapon_present_before = n0.weapon_present_before
                d.weapon_exec_context = "in_frame_hook:" .. tostring(_hook.method_name)
                d.weapon_hook_ticks_per_s = _hook.rate()
                d.reason = "in-frame hook not ticking (" .. tostring(_hook.method_name or _hook.install_error)
                    .. "); no native call"
                write_response(pend.file_seq, d)
            end
            if nres == nil then return end
        end
    else
        nres = perform_session_native({
            native_requested = true, sequence = seq, descriptor = d.descriptor, ready = pend.ready,
            grant_delivery_id = d.grant_delivery_id,       -- capacity redelivery guard binding
        })
        if nres.inframe ~= nil then
            pend.nres, pend.hook_wait = nres, true
            _hook.result = nil
            _hook.pending = { kind = nres.inframe.kind, id = nres.inframe.id, plan = nres.inframe.plan,
                              seq = seq, t = now_clock() }
            return
        end
        if nres.postcheck ~= nil then
            pend.post, pend.nres = nres.postcheck, nres
            _state.unresolved_call = true          -- issued; unresolved until _Unlock reads true
        end
    end
    if pend.post ~= nil and pend.post.mod_id ~= nil then
        local mowned = read_mod_owned(pend.post.mod_id)
        if mowned == true then
            nres.after_qty, nres.measured_delta = 1, 1
            nres.observed_delta, nres.ambiguous, nres.mod_result = true, false, "acquired"
            _state.unresolved_call = false
            -- Diagnostic only: records the unit bits of the mod item and the perk (a vanilla pickup sets the item to
            -- 0x80 and the perk to 0x84).
            nres.mod_unit_item_bits = read_weapon_bits(MOD_ITEM_ID)
            nres.mod_unit_perk_bits = read_weapon_bits(pend.post.mod_id)
        elseif _state.poll_count < pend.post.until_poll then
            return                                 -- keep waiting (bounded ~2 s)
        else
            nres.mod_result = "unconfirmed"
            nres.blocker = "mod not in the passive skill list within the post-check window (unconfirmed)"
        end
        pend.post = nil
    end
    if pend.post ~= nil and pend.post.capacity_perk ~= nil then
        -- capacity_item read-back: _Level exactly before+1 is acquired; any other level, or none within the window,
        -- is unconfirmed (ambiguous). Source and dst quantities are only reported.
        local pp = pend.post
        local _, _, lv = read_perk_unlocked(pp.capacity_perk)
        if lv ~= nil then nres.capacity_level_after = lv end
        local resolved = true
        if lv == pp.level_before + 1 then
            nres.after_qty, nres.measured_delta = lv, 1
            nres.observed_delta, nres.ambiguous, nres.capacity_result = true, false, "acquired"
            _state.unresolved_call = false
        elseif lv ~= nil and lv ~= pp.level_before then
            nres.after_qty, nres.measured_delta = lv, lv - pp.level_before
            nres.capacity_result = "unconfirmed"
            nres.blocker = "capacity perk _Level moved " .. fmt_int(pp.level_before) .. " -> " .. fmt_int(lv)
                .. " (not exactly +1; unconfirmed)"
        elseif _state.poll_count < pp.until_poll then
            resolved = false                           -- keep waiting (bounded ~2 s)
        else
            nres.capacity_result = "unconfirmed"
            nres.blocker = "capacity perk _Level did not read before+1 within the post-check window (unconfirmed)"
        end
        if not resolved then return end
        local cinv = singleton(T_INVENTORY)
        local rs, sq = read_inventory_readable_and_quantity(cinv, { inventory_resource_id = pp.src })
        if rs and type(sq) == "number" then nres.capacity_src_qty_after = sq end
        if pp.dstn > 0 then
            local rd, dq = read_inventory_readable_and_quantity(cinv, { inventory_resource_id = pp.dst })
            if rd and type(dq) == "number" then nres.capacity_dst_after = dq end
        end
        pend.post = nil
    end
    if pend.post ~= nil and pend.post.weapon_id ~= nil then
        local wid = pend.post.weapon_id
        local present = read_weapon_present(singleton(T_INVENTORY), wid)
        local pp = pend.post
        if pp.swap == true then
            -- acquire_swap: read-only wait for the player's decision. The swap menu is not a popup_capture or pause
            -- signal by itself, so UI activity since the call is the only sign it opened; a decline is concluded early
            -- only after activity was seen and the UI went calm.
            local now = now_clock()
            local owned = read_weapon_owned(wid)
            local pn = read_pause_count()
            local quiet = read_ui_quiet()
            if (pn ~= nil and pn > 0) or (quiet ~= nil and quiet <= (now - pp.t0) + 0.5) then pp.seen = true end
            if pp.verdict == nil and present == true then pp.verdict, pp.verdict_t = "acquired", now end   -- swapped in
            -- Calm means the pause list is empty and the UI quiet, held. Swapped in: the shorter swap_unlock_quiet and
            -- swap_unlock_grace (capped by the full values). No verdict yet or declined: the full
            -- WEAPON_UI_QUIET_SECONDS plus swap_grace (decline evidence).
            local swapped = pp.verdict == "acquired"
            local need_quiet = swapped and math.min(WEAPON_UI_QUIET_SECONDS, WEAPON_GATES.swap_unlock_quiet)
                or WEAPON_UI_QUIET_SECONDS
            local need_grace = swapped and math.min(WEAPON_GATES.swap_grace, WEAPON_GATES.swap_unlock_grace)
                or WEAPON_GATES.swap_grace
            local calm = pn == 0 and quiet ~= nil and quiet >= need_quiet
            if calm then pp.calm_since = pp.calm_since or now else pp.calm_since = nil end
            local calm_held = pp.calm_since ~= nil and (now - pp.calm_since) >= need_grace
            if pp.verdict == nil and owned == true then
                if (pp.seen and calm_held) or now >= pp.until_clock then
                    pp.verdict, pp.verdict_t = "acquired_not_slotted", now
                end
            end
            if pp.verdict == nil then
                if now < pp.until_clock then return end               -- still deciding (bounded)
                nres.weapon_result = "unconfirmed"
                nres.blocker =
                    "acquireItem returned cleanly but neither hasGadgetFromID nor the found bit read true within the swap-decision window (ambiguous)"
                pend.post = nil
            else
                -- Unlock only while the swap menu is surely closed: calm held for swap_grace; if never calm, one extra
                -- swap_grace window after max(window end, verdict), then unlock anyway (noted in the response).
                local force_at = math.max(pp.until_clock, pp.verdict_t) + WEAPON_GATES.swap_grace
                if not calm_held and now < force_at then return end
                if not calm_held then nres.weapon_unlock_note = "unlocked_without_calm_ui" end
                nres.after_qty, nres.measured_delta = 1, 1
                nres.observed_delta, nres.ambiguous, nres.weapon_result = true, false, pp.verdict
                nres.weapon_found_bit = owned
                _state.unresolved_call = false
                pend.post = nil
                -- ONE in-frame unlockWeapon (weapon_unlock_after_acquire)
                pend.unlock_followup, pend.hook_wait = true, true
                _hook.result = nil
                _settle.last_weapon_call = now_clock()
                _hook.pending = { kind = "weapon", id = wid, plan = "unlock_only", seq = seq, t = now_clock() }
                return
            end
        elseif present == true then
            nres.after_qty, nres.measured_delta = 1, 1
            nres.observed_delta, nres.ambiguous, nres.weapon_result = true, false, "acquired"
            nres.weapon_found_bit = read_weapon_owned(wid)         -- diagnostic only (nil = unreadable, omitted)
            _state.unresolved_call = false
            -- The acquire is the delivery; the loadout unlock is only reported (a fault in it still stops the session).
            nres.unlock = { weapon_unlock_result = "unlock_unavailable" }   -- no native call off-frame
        elseif _state.poll_count < pend.post.until_poll then
            return                                 -- keep waiting (bounded ~2 s)
        else
            nres.weapon_result = "unconfirmed"
            nres.blocker =
                "acquireItem returned cleanly but hasGadgetFromID did not read true within the post-check window (ambiguous)"
        end
        pend.post = nil
    end
    if pend.post ~= nil then
        local unlocked = read_perk_unlocked(pend.post.perk_id)
        if unlocked == true then
            nres.after_qty, nres.measured_delta = 1, 1
            nres.observed_delta, nres.ambiguous, nres.perk_result = true, false, "unlocked"
            _state.unresolved_call = false
        elseif _state.poll_count < pend.post.until_poll then
            return                                 -- keep waiting (bounded ~2 s)
        else
            nres.perk_result = "unconfirmed"
            nres.blocker = "perk _Unlock did not read true within the post-check window (unconfirmed)"
        end
        pend.post = nil
    end
    d.grant_kind, d.perk_result, d.weapon_result = nres.grant_kind, nres.perk_result, nres.weapon_result
    d.mod_result = nres.mod_result
    d.capacity_result, d.capacity_perk_id = nres.capacity_result, nres.capacity_perk_id
    d.capacity_level_before, d.capacity_level_after = nres.capacity_level_before, nres.capacity_level_after
    d.capacity_src_qty_before, d.capacity_src_qty_after = nres.capacity_src_qty_before, nres.capacity_src_qty_after
    d.capacity_dst_before, d.capacity_dst_after = nres.capacity_dst_before, nres.capacity_dst_after
    d.capacity_floor = nres.capacity_floor
    if nres.deferred == true then
        local now = now_wall()
        if now == nil or now > pend.deadline then
            _state.pending = nil
            d.reason = "readiness deadline reached; no native call (" .. tostring(nres.blocker) .. ")"
            write_response(pend.file_seq, d)
        end
        return
    end
    _state.pending = nil
    d.call_issued = nres.call_issued == true
    d.call_returned = nres.call_returned == true
    d.observed_delta = nres.observed_delta == true
    d.before_qty, d.after_qty, d.measured_delta = nres.before_qty, nres.after_qty, nres.measured_delta
    d.weapon_bullets = nres.weapon_bullets
    d.weapon_exec_context, d.weapon_hook_ticks_per_s = nres.weapon_exec_context, nres.weapon_hook_ticks_per_s
    d.weapon_present_before, d.weapon_found_bit = nres.weapon_present_before, nres.weapon_found_bit
    d.weapon_settle_seconds, d.weapon_ui_quiet_seconds = nres.weapon_settle_seconds, nres.weapon_ui_quiet_seconds
    d.weapon_scene_changes = nres.weapon_scene_changes
    d.weapon_scene_stable_seconds, d.weapon_pause_entries = nres.weapon_scene_stable_seconds, nres.weapon_pause_entries
    d.weapon_since_last_call_seconds = nres.weapon_since_last_call_seconds
    d.weapon_unlock_note = nres.weapon_unlock_note
    d.weapon_plan, d.weapon_class, d.weapon_slot_state = nres.weapon_plan, nres.weapon_class, nres.weapon_slot_state
    d.unlock = nres.unlock
    d.mod_factory_count, d.mod_factory_count_type, d.mod_count_set = nres.mod_factory_count,
        nres.mod_factory_count_type, nres.mod_count_set
    d.mod_unit_item_bits, d.mod_unit_perk_bits = nres.mod_unit_item_bits, nres.mod_unit_perk_bits
    if nres.blocker ~= nil then d.reason = tostring(nres.blocker) end
    if nres.ambiguous == true then
        _state.unresolved_call = true
        halt("ambiguous native outcome at sequence " .. fmt_int(seq) .. ": " .. tostring(nres.blocker))
    elseif d.observed_delta == true then
    end
    write_response(pend.file_seq, d)
    if nres.halt_after == true then
        halt("weapon unlock faulted after a delivered acquire at sequence " .. fmt_int(seq) .. "; session stopped")
    end
end

local function do_poll_once()
    if _state.terminal or _instance == nil then return end
    if _state.pending ~= nil then
        local ok, err = pcall(resume_pending)
        if not ok then
            local pend = _state.pending
            _state.pending = nil
            halt("resume_pending raised: " .. tostring(err))
            if pend ~= nil then _state.answered[pend.file_seq] = true end
        end
        return
    end
    -- Lowest unanswered sequence; scan a bounded window above it (gap detection).
    local base = 1
    while _state.answered[base] == true do base = base + 1 end
    for n = base, base + SCAN_AHEAD do
        if _state.answered[n] ~= true then
            local text, rerr = read_capped(_state.child_dir .. request_name(n))
            if text ~= nil then
                local req, derr, permanent = decode_json_object(text)
                if req == nil then
                    _state.last_error = "request " .. fmt_int(n) .. " decode: " .. tostring(derr)
                    if permanent then
                        halt("request " .. fmt_int(n) .. " is not an acceptable JSON object: " .. tostring(derr))
                        _state.answered[n] = true     -- cannot be echoed; stop re-reading it
                    end
                    return      -- transient (maybe a partial write): retry next poll, nothing burned
                end
                local ok, err = pcall(function()
                    process_request(n, req)
                    if _state.pending ~= nil then resume_pending() end
                end)
                if not ok then
                    halt("process_request raised: " .. tostring(err))
                    _state.answered[n] = true
                    _state.pending = nil
                end
                return
            elseif rerr ~= nil then
                _state.last_error = "request read: " .. rerr
            end
        end
    end
end

-- ===========================================================================
-- Frame callback (re.on_frame only), bounded by the session limits.
-- ===========================================================================
-- Low-rate file read (no native call, no hook) that looks for a renewed lease once an authorization is latched.
-- Never halts; an unacceptable renewal is only counted and its reason recorded in the status file.
local function poll_lease_renewal(wall)
    if _state.session_auth == nil or _state.lease_deadline == nil or _state.halted then return end
    local period = RENEWAL_POLL_SECONDS
    if (_state.lease_deadline - wall) < RENEWAL_FAST_WINDOW_SECONDS then period = RENEWAL_POLL_FAST_SECONDS end
    local last = _state.last_renewal_poll_wall
    if last ~= nil and (wall - last) < period then return end
    _state.last_renewal_poll_wall = wall
    local auth, why = read_session_authorization()
    if auth == nil then record_renewal_ignored(why); return end
    local accepted, reason = renew_lease_from(auth, wall)
    if accepted == true then write_status() elseif accepted == false then record_renewal_ignored(reason) end
end

local function frame_tick()
    if _state.terminal then return end
    local wall = now_wall()
    if wall == nil then
        go_terminal("wall clock unavailable or non-finite; session ended")
        return
    end
    if _state.started_wall == nil then _state.started_wall = wall end
    if _state.last_activity_wall == nil then _state.last_activity_wall = wall end
    if (wall - _state.started_wall) > SESSION_HARD_MAX_SECONDS then
        go_terminal("session lifetime hard ceiling reached; session ended")
        return
    end
    if _state.session_auth == nil then
        -- no authorization latched yet: no native call is possible, so the only bound is the hard ceiling above
    elseif _state.lease_deadline ~= nil and wall > _state.lease_deadline then
        go_terminal("session lease expired without renewal; session ended")
        return
    else
        poll_lease_renewal(wall)
    end
    local idle_limit = REQUEST_WAIT_SECONDS
    if _state.session_auth == nil then idle_limit = SESSION_HARD_MAX_SECONDS end   -- pre-latch: no authority to bound
    if _state.session_auth ~= nil and type(_state.session_auth.idle_timeout_seconds) == "number" then
        idle_limit = _state.session_auth.idle_timeout_seconds
    end
    if _state.pending == nil and (wall - _state.last_activity_wall) > idle_limit then
        go_terminal("idle timeout reached with no request; session ended")
        return
    end
    if not _state.hello_written and _state.setup_error == nil then
        do_setup()
        if _state.terminal then return end
    end
    local t = now_clock()
    if _hook.probe and _state.child_dir ~= nil and (_hook.last_status_clock == nil
        or (t - _hook.last_status_clock) >= _hook.status_period) then
        _hook.last_status_clock = t
        write_status()
    end
    if (t - _state.last_poll_clock) < POLL_PERIOD then return end
    _state.last_poll_clock = t
    _state.poll_count = _state.poll_count + 1
    if #_hook.entries == 0 and _hook.attempts < 20 then _hook.attempts = _hook.attempts + 1; pcall(_hook.install) end
    pcall(settle_update)                          -- weapon settle gate: cheap reads at poll rate
    do_poll_once()
end

if type(re) == "table" and type(re.on_frame) == "function" then
    re.on_frame(function()
        local ok, err = pcall(frame_tick)
        if not ok then go_terminal("frame fault: " .. tostring(err)) end
    end)
end

if type(re) == "table" and type(re.on_draw_ui) == "function" then
    re.on_draw_ui(function()
        pcall(function()
            if type(imgui) ~= "table" then return end
            if not imgui.collapsing_header("Pragmata AP (item delivery)") then return end
            imgui.text("GATE_ENABLED=" .. tostring(_state.gate_enabled) .. " purpose: " .. SESSION_PURPOSE)
            imgui.text(string.format("expected_seq: %s halted: %s native_calls: %d responses: %d",
                tostring(_state.expected_seq), tostring(_state.halted), _state.native_calls, _state.responses_written))
            if _state.halt_reason ~= nil then imgui.text("halt: " .. tostring(_state.halt_reason)) end
            imgui.text("terminal: " .. tostring(_state.terminal))
            if _state.terminal_reason ~= nil then imgui.text("terminal reason: "
                .. tostring(_state.terminal_reason)) end
            if _state.setup_error ~= nil then imgui.text("note: " .. tostring(_state.setup_error)) end
        end)
    end)
end

local _public = {
    bootstrap_path = "reframework/data/" .. BOOTSTRAP_PATH,
    child_prefix = CHILD_PREFIX,
    hello_filename = HELLO_FILENAME,
    session_auth_filename = SESSION_AUTH_FILENAME,
    request_filename = request_name,
    response_filename = response_name,
    protocol_version = PROTOCOL_VERSION,
    purpose = SESSION_PURPOSE,
    poll_hz = POLL_HZ,
    session_max_seconds = SESSION_MAX_SECONDS,
    session_hard_max_seconds = SESSION_HARD_MAX_SECONDS,
    renewal_poll_seconds = RENEWAL_POLL_SECONDS,
    request_wait_seconds = REQUEST_WAIT_SECONDS,
    ready_deadline_seconds = READY_DEADLINE_SECONDS,
    weapon_ready_deadline_seconds = WEAPON_READY_DEADLINE_SECONDS,
    max_sequence_hard = MAX_SEQUENCE_HARD,
    gate_enabled = GATE_ENABLED,     -- false in the source; the launcher flips the gate in the installed copy
    reused = false, completed = true,
    run = function()
        if not _state.hello_written and not _state.terminal and _state.setup_error == nil then do_setup() end
        return _state
    end,
    poll = function()
        local ok, err = pcall(frame_tick)
        if not ok then go_terminal("poll fault: " .. tostring(err)) end
        return _state
    end,
    state = _state,
}

_guard.public = _public
_guard.completed = true

return _public
