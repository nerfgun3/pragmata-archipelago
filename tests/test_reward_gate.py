"""test_reward_gate.py -- mocked (Lupa) checks for the default-off vanilla reward suppression gate
(lua/autorun/pragmata_ap/reward_gate.lua) and its host branches in acquisition_observer.lua (acquireItems window),
weapon_pickup_observer.lua (pickDropItem skip) and popup_capture_observer.lua (acquireInventoryItemMain dispatch).

Mock-only: covers windows, keys, refusals and flags, not live behaviour.

Run:  python -I -m unittest discover -s tests -p test_reward_gate.py
"""
import json
import pathlib
import re
import unittest

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
MODULE = LUA_SRC / "pragmata_ap" / "reward_gate.lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover
    LuaRuntime = None

SPAWN = [0x88, 0xBF, 0x4A, 0xFF, 0x34, 0x12, 0x78, 0x56, 0x9A, 0xBC, 0xDE, 0xF0, 0x01, 0x23, 0x45, 0x67]
BOX = [0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xF0, 0x01]
PROP = [0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10]
D1, D2, D3 = ([0xD1, 0x01] + list(range(2, 16)), [0xD2, 0x02] + list(range(2, 16)),
              [0xD3, 0x03] + list(range(2, 16)))   # drop container ContextIDs
UC, FILAMENT, GEN_CHIP, RED_GATE_KEY, LIM_ERASER = 1977221562, 2227368435, 594303752, 2429803748, 3553535700
CABIN_COIN, REM_ID, SIM_ID = 701076331, 2817286685, 3156353611
A_CONT, A_POS, A_BOX, A_PROP, A_SIM, A_REM = 120000000001, 120000000002, 110000000001, 150000000001, 460000000001, \
    500000000001
FLAGS = ("SUPPRESS_CONTAINERS_ENABLED", "SUPPRESS_PROPS_ENABLED", "SUPPRESS_PROPS_LOG_ONLY",
         "SUPPRESS_SIM_REWARDS_ENABLED", "SUPPRESS_REM_GIFT_ENABLED")


def guid(b):
    return "%08x-%04x-%04x-%s-%s" % (b[0] | b[1] << 8 | b[2] << 16 | b[3] << 24, b[4] | b[5] << 8, b[6] | b[7] << 8,
                                     "".join("%02x" % x for x in b[8:10]), "".join("%02x" % x for x in b[10:16]))


def lua_bytes(b):
    return "{" + ",".join(str(x) for x in b) + "}"


def _code(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


SETUP = r"""
Mock = require('mock_sdk')
H = Mock.hook_harness()
registry = { types = {}, singletons = {}, hook = H }
local function typ(name, methods, fields)
  local t = Mock.simple_type(name)
  function t:get_method(n) return methods[n] end
  function t:get_field(n) return (fields or {})[n] end
  return t
end
-- hookable method whose params report is_value_type() == false (reference types)
local function hm(name, params, decl, fn)
  local m = Mock.hookable_method(name, false, params, 'System.Void', fn, decl)
  for _, p in ipairs(m:get_param_types()) do function p:is_value_type() return false end end
  return m
end
local function meta_method(name, params, fn)
  local ptypes = {}
  for i, p in ipairs(params) do ptypes[i] = Mock.simple_type(p) end
  local m = {}
  function m:get_name() return name end
  function m:is_static() return false end
  function m:get_num_params() return #ptypes end
  function m:get_param_types() return ptypes end
  function m:call(this, ...) return fn(this, ...) end
  return m
end
local IM = 'app.InventoryManager'
local OPTS = 'app.InventoryManager.AcquireItemOptions'
registry.types['app.DropItemContainerObject'] = typ('app.DropItemContainerObject',
  { ['acquireItems()'] = Mock.hookable_method('acquireItems', false, {}, 'System.Void') })
registry.types['app.TreasureBoxPropDriver'] = typ('app.TreasureBoxPropDriver',
  { ['onItemDropEvent(via.GameObject)'] = hm('onItemDropEvent', {'via.GameObject'}, 'app.TreasureBoxPropDriver') })
registry.types[IM] = typ(IM, {
  pickDropItem = hm('pickDropItem', {'app.AcquisitionItemInfo', 'app.InventoryManager.PickDropItemArgs'}, IM),
  acquireWeaponItem = hm('acquireWeaponItem', {'app.WeaponItemInfo', 'System.Action`1<app.WeaponItemInfo>', OPTS}, IM),
  acquireItemMain = hm('acquireItemMain', {'app.AcquisitionItemInfo', OPTS}, IM, ITEM_MAIN_PIN),
  acquireInventoryItemMain = hm('acquireInventoryItemMain', {'System.UInt32', 'System.Int32', OPTS}, IM) })
registry.types['app.GetItemSettings.Param'] = typ('app.GetItemSettings.Param', {
  ['triggerProcess(app.InteractTrigger)'] = hm('triggerProcess', {'app.InteractTrigger'}, 'app.GetItemSettings.Param',
                                               TRIGGER_PIN) })
registry.types['app.MapDataManager'] = typ('app.MapDataManager', {
  ['setGetItemContextId(app.ContextID)'] = hm('setGetItemContextId', {'app.ContextID'}, 'app.MapDataManager') })
registry.types['app.MissionManager'] = typ('app.MissionManager',
  { ['applyReward()'] = Mock.hookable_method('applyReward', false, {}, 'System.Void', SIM_PIN, 'app.MissionManager') },
  { CurrentData = {}, lastData = {}, CurrentObserver = {} })
local D5 = 'app.Ch05000SafeRoomTalkDriver'
registry.types[D5] = typ(D5, {
  ['onMenuChangeAction(System.UInt32, app.Ch05000GiftInfo, System.UInt32)'] =
      hm('onMenuChangeAction', {'System.UInt32', 'app.Ch05000GiftInfo', 'System.UInt32'}, D5),
  ['updateGiftMenuSelectedWait()'] = hm('updateGiftMenuSelectedWait', {}, D5),
  onGiftCutScenePlayEnd = hm('onGiftCutScenePlayEnd', {'EventArgs'}, D5),
  ['openGiftResultUI(System.UInt32, System.Int32)'] = hm('openGiftResultUI', {'System.UInt32', 'System.Int32'}, D5) })
registry.types['app.gui.ui5130'] = typ('app.gui.ui5130',
  { ['executeGift(System.Int32)'] = hm('executeGift', {'System.Int32'}, 'app.gui.ui5130') })
registry.types['app.Ch06000SafeRoomTalkDriver'] = typ('app.Ch06000SafeRoomTalkDriver',
  { ['onDemoTriggerEvent(System.UInt32)'] = hm('onDemoTriggerEvent', {'System.UInt32'}, 'app.Ch06000SafeRoomTalkDriver') })
registry.types['via.Component'] = typ('via.Component',
  { ['get_GameObject()'] = Mock.pos_getter('get_GameObject', 'via.GameObject', '__gameobject') })
registry.types['via.GameObject'] = typ('via.GameObject',
  { ['get_Transform()'] = Mock.pos_getter('get_Transform', 'via.Transform', '__transform'),
    ['getComponent(System.Type)'] = meta_method('getComponent', { 'System.Type' }, function(this, t)
      if t == nil then return nil end
      if t.__systype == 'app.PropSpawnParam' then return this:get_field('__spawn') end
      return this:get_field('__c:' .. tostring(t.__systype))   -- drop container / ItemCore lookups (box_pre)
    end) })
registry.types['via.Transform'] = typ('via.Transform',
  { ['get_Position()'] = Mock.pos_getter('get_Position', 'via.vec3', '__vec3'),
    ['get_Parent()'] = meta_method('get_Parent', {}, function(this) return this:get_field('__parent') end) })
Mock.install(registry)
sdk.typeof = function(n) return { __systype = n } end
T = 100.0
os.clock = function() return T end
EP = require('pragmata_ap')
RG = require('pragmata_ap.reward_gate')
AO = require('pragmata_ap.acquisition_observer')
WP = require('pragmata_ap.weapon_pickup_observer')
PC = require('pragmata_ap.popup_capture_observer')
H:map('inv', Mock.typed_object({}, IM))
function enc(b) return EP._json_encode(b) end
function hook_of(name)
  for _, r in ipairs(H.registered) do if r.method.__name == name then return r end end
  return nil
end
function hook_count(name)
  local n = 0
  for _, r in ipairs(H.registered) do if name == nil or r.method.__name == name then n = n + 1 end end
  return n
end
function g(b) return Mock.guid(b) end
function ctxid(b) return Mock.typed_object({ _RawID = Mock.guid(b) }, 'app.ContextID') end
function container(x, y, z, spawn, ctx, tn)
  local tr = Mock.typed_object({ __vec3 = Mock.vec3(x, y, z) }, 'via.Transform')
  local sp = spawn and Mock.typed_object({ _ID = Mock.guid(spawn) }, 'app.PropSpawnParam') or nil
  local go = Mock.typed_object({ __transform = tr, __spawn = sp }, 'via.GameObject')
  local core = ctx and Mock.typed_object({ _ContextID = ctxid(ctx) }, 'app.ItemCore') or nil
  return Mock.typed_object({ __gameobject = go, _ItemCore = core }, tn or 'app.DropItemContainerObject')
end
function item(id, qty, weapon, perk)
  return Mock.typed_object({
    _ItemQuantityInfo = Mock.typed_object({ _ID = id, _Quantity = qty }, 'app.ItemQuantityInfo'),
    _WeaponInfo = weapon and Mock.typed_object({ _ID = weapon }, 'app.WeaponItemInfo') or nil,
    _PerkInfo = perk and Mock.typed_object({ _PerkID = perk }, 'app.PerkItemInfo') or nil }, 'app.AcquisitionItemInfo')
end
-- node pickup: family item 2943986455 + a PerkItemInfo with set_field (opts: item_id, set_fail, set_ignored)
function node_item(qty, perk, opts)
  opts = opts or {}
  local p = Mock.typed_object({ _ItemID = opts.item_id or 2943986455, _PerkID = perk, _Count = qty }, 'app.PerkItemInfo')
  function p:set_field(n, v)
    if opts.set_fail then error('set_field failed') end
    if not opts.set_ignored then self.__fields[n] = v end
  end
  LAST_PERK = p
  return Mock.typed_object({ _ItemQuantityInfo = Mock.typed_object({ _ID = 2943986455, _Quantity = qty },
                                                                  'app.ItemQuantityInfo'),
                             _PerkInfo = p }, 'app.AcquisitionItemInfo')
end
function slot(id, qty) return Mock.typed_object({ _ID = id, _Quantity = qty }, 'app.ItemSlotInfo') end
KEYS_NOW = 1000
function keys(doc)
  KEYDOC = doc
  if type(doc) == 'table' and doc.written_at == nil and not NO_WRITTEN_AT then doc.written_at = KEYS_NOW end
  KEYTEXT = (KEYTEXT or '') .. 'x'
  RG._internals.env({ open = function() return { read = function() return KEYTEXT end, close = function() end } end,
                      json_load = function() return KEYDOC end, time = function() return KEYS_NOW end })
  T = T + 2
  RG.poll()
end
function install(hosts)
  AO.set_enabled(true); AO.try_install({ sdk = sdk })
  WP.set_enabled(true); WP.try_install({ sdk = sdk, thread = thread })
  return RG.try_install({ sdk = sdk, hosts = hosts or { container_acquire = true, pick_drop_item = true } })
end
-- acquireItems PRE -> (pickDropItem PRE/POST, optional) -> acquireItems POST; returns the pickDropItem verdict.
function take(c, acq, delay)
  H:map('c', c); H:map('acq', acq)
  local ac, pk = hook_of('acquireItems'), hook_of('pickDropItem')
  table.insert(H._storage_stack, {})
  ac.pre({ 'ctx', 'c' })
  if delay then T = T + delay end
  local v = nil
  if acq ~= nil then
    table.insert(H._storage_stack, {})
    v = pk.pre({ 'ctx', 'inv', 'acq', 'args' })
    pk.post('RET')
    table.remove(H._storage_stack)
  end
  ac.post('RET')
  table.remove(H._storage_stack)
  return v
end
-- The drop item GameObject handed to onItemDropEvent = container c's own GameObject, answering getComponent for
-- c's runtime type and app.ItemCore (core: that ItemCore, default c's _ItemCore).
function drop_go(c, core)
  local go = c:get_field('__gameobject')
  go.__fields['__c:' .. c:get_type_definition():get_full_name()] = c
  go.__fields['__c:app.ItemCore'] = core or c:get_field('_ItemCore')
  return go
end
-- onItemDropEvent PRE/POST of box driver drv with GameObject argument go (nil = unconvertible argument).
function box_drop(drv, go)
  H:map('c', drv); H:map('go', go)
  local bx = hook_of('onItemDropEvent')
  bx.pre({ 'ctx', 'c', 'go' })
  bx.post('RET')
end
function addr_obj(o, a) function o:get_address() return a end; return o end
function pick_alone(acq)
  H:map('acq', acq)
  return hook_of('pickDropItem').pre({ 'ctx', 'inv', 'acq', 'args' })
end
function param(ctx, id, qty)
  return Mock.typed_object({ _PropCoreContextID = ctxid(ctx), _Items = Mock.array({ slot(id, qty) }) },
                           'app.GetItemSettings.Param')
end
-- triggerProcess PRE -> acquireItemMain PRE (per item) -> POST; returns the list of acquireItemMain verdicts.
function prop_take(p, items, delay)
  H:map('p', p)
  local tp, im = hook_of('triggerProcess'), hook_of('acquireItemMain')
  tp.pre({ 'ctx', 'p', 'trig' })
  if delay then T = T + delay end
  local out = {}
  for i, a in ipairs(items) do H:map('a' .. i, a); out[i] = im.pre({ 'ctx', 'inv', 'a' .. i, nil }) end
  tp.post('RET')
  return out
end
-- opts: observer = CurrentObserver.CurrentData id; clear = 'fail' (Clear raises) | 'ignored' (Clear keeps _size)
CLEARS = 0
function mission(cur, last, items, opts)
  opts = opts or {}
  local unit = function(id) return id and Mock.typed_object({ ID = Mock.typed_object({ Hash = id }, 'app.ObjectDefine') },
                                                             'app.MissionUserdata.Unit') or nil end
  local list = Mock.typed_object({ _items = Mock.array(items), _size = #items }, 'System.Collections.Generic.List`1')
  function list:call(n)
    if n ~= 'Clear' or opts.clear == 'fail' then error('call failed') end
    CLEARS = CLEARS + 1
    if opts.clear ~= 'ignored' then self.__fields._size = 0 end
  end
  local obs = opts.observer and Mock.typed_object({ CurrentData = unit(opts.observer) }, 'app.MissionObserver') or nil
  return Mock.typed_object({ CurrentData = unit(cur), lastData = unit(last), CurrentObserver = obs, rewardItems = list },
                           'app.MissionManager')
end
function reward(name) return hook_of('applyReward').pre({ 'ctx', name }) end
function sim_keys(sims, seed)
  keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', slot = 'P1', seed = seed or 's',
         sims = sims, shuffled_item_ids = {} })
end
function block() return enc(RG.block()) end
"""

KEYS = """{ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', slot = 'P1', seed = 's',
  containers = { { ap = %d, spawn_id = '%s' }, { ap = %d, pos = { 10.0, 2.0, 3.0 } } },
  boxes = { { ap = %d, guid = '%s' }, { ap = 110000000009, guid = 'aaaaaaaa-0000-0000-0000-000000000009',
            pos = { 28.2406, -10.2826, 101.9729 }, item_ids = { 7, %d } } }, props = { { ap = %d, guid = '%s' } },
  sims = { { ap = %d, mission_id = %d } }, rem_gifts = { { ap = %d, rem_id = %d } }, shuffled_item_ids = SHUF }""" % (
    A_CONT, guid(SPAWN).upper(), A_POS, A_BOX, guid(BOX), UC, A_PROP, guid(PROP), A_SIM, SIM_ID, A_REM, REM_ID)


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class Gate(unittest.TestCase):
    def rt(self, trigger_pin="0x1457C7910", item_pin="0x140830B10", sim_pin="0x1447C1890"):
        rt = LuaRuntime(unpack_returned_tuples=True)
        rt.execute('package.path = "%s/?.lua;%s/?.lua;" .. package.path'
                   % (str(LUA_SRC).replace("\\", "/"), str(LUA_TEST).replace("\\", "/")))
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute(SETUP.replace("TRIGGER_PIN", trigger_pin).replace("ITEM_MAIN_PIN", item_pin)
                   .replace("SIM_PIN", sim_pin))
        return rt

    def gate(self, cfg, keys=True, shuffled="{}", hosts=None, **kw):
        rt = self.rt(**kw)
        rt.execute("RG.configure(%s)" % cfg)
        rt.execute("ST = install(%s)" % (hosts or "nil"))
        if keys:
            rt.execute("keys(%s)" % KEYS.replace("SHUF", shuffled))
        return rt

    def blk(self, rt):
        return json.loads(rt.eval("block()"))

    # -- containers / pickups / boxes ---------------------------------------------------------------------------------
    def test_container_window_open_close_expiry(self):
        rt = self.gate("{ containers = true }")
        self.assertEqual(rt.eval("ST.containers"), "armed")
        self.assertEqual(rt.eval("RG.wants('containers')"), True)
        sp = lua_bytes(SPAWN)
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (sp, UC)), "SKIP_ORIGINAL")
        self.assertEqual(rt.eval("RG._internals.windows().container == nil"), True)     # POST closed it
        self.assertEqual(rt.eval("pick_alone(item(%d, 5))" % UC), "CALL_ORIGINAL")       # no window: never skipped
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5), 0.6)" % (sp, UC)), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual(b["counters"]["skipped"], 1)
        self.assertEqual(b["counters"]["window_expired"], 1)
        ev = [e for e in b["events"] if e["reason"] == "suppressed"]
        self.assertEqual(len(ev), 1)
        e = ev[0]
        self.assertEqual((e["kind"], e["key"], e["ap"], e["match"], e["item_id"], e["qty"], e["skipped"], e["log_only"]),
                         ("container", guid(SPAWN), A_CONT, "spawn_id", UC, 5, True, False))
        self.assertEqual(list(e.keys()), ["seq", "t", "kind", "key", "ap", "match", "item_id", "qty", "skipped",
                                          "log_only", "reason", "type", "method", "in_flight"])
        self.assertEqual(list(b.keys()), ["schema", "state", "blocker", "keys_loaded", "keys_error", "counters", "events",
                                          "node_replace", "node_display", "expander", "box_link"])
        self.assertEqual(b["box_link"], {"state": "armed", "blocker": None, "marks": 0})
        # props off
        self.assertEqual(b["expander"], {"mode": "armed", "state": "off", "blocker": None, "armed": 0, "quiet": 0})
        self.assertEqual(b["node_replace"], "log_only")                                  # sub-mode default
        # spawn hook type not mocked here
        self.assertEqual((b["node_display"]["mode"], b["node_display"]["state"]),
                         ("armed", "unverified"))
        self.assertEqual(b["schema"], "pragmata.reward_suppress/1")
        self.assertEqual(b["state"], {"containers": "armed", "props": "off", "sims": "off", "rem_gift": "off"})
        self.assertEqual(b["keys_loaded"], {"containers": 2, "boxes": 2, "props": 1, "props_armed": 0, "sims": 1,
                                            "rem_gifts": 1, "shuffled": 0})
        self.assertIsNone(b["keys_error"])
        self.assertEqual([x["seq"] for x in b["events"]], sorted(x["seq"] for x in b["events"]))

    def test_container_key_match_vs_mismatch(self):
        rt = self.gate("{ containers = true }")
        other = lua_bytes(list(reversed(SPAWN)))
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (other, UC)), "CALL_ORIGINAL")
        self.assertEqual(rt.eval("take(container(10.03,2,3), item(%d, 1))" % FILAMENT), "SKIP_ORIGINAL")   # 0.03 m
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(10.1,2,3), item(%d, 1))" % FILAMENT), "CALL_ORIGINAL")    # 0.1 m
        self.assertEqual(rt.eval("take(container(50,0,0,nil,%s), item(%d, 2))" % (lua_bytes(BOX), UC)), "SKIP_ORIGINAL")
        b = self.blk(rt)
        hits = [(e["kind"], e["match"], e["ap"]) for e in b["events"] if e["reason"] == "suppressed"]
        self.assertEqual(hits, [("container", "position", A_POS), ("box", "context_id", A_BOX)])
        self.assertEqual(b["counters"]["vanilla_no_key"], 2)
        # two entries inside the tolerance = ambiguous = vanilla
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', containers = {"
                   " { ap = 1, pos = { 1, 1, 1 } }, { ap = 2, pos = { 1.02, 1, 1 } } } })")
        self.assertEqual(rt.eval("take(container(1.01,1,1), item(%d, 1))" % FILAMENT), "CALL_ORIGINAL")

    def test_container_item_ids_match_mismatch_and_absent(self):
        rt = self.gate("{ containers = true }")
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', containers = {"
                   " { ap = 7, pos = { 20, 0, 0 }, item_ids = { %d } }, { ap = 8, pos = { 30, 0, 0 } } } })" % UC)
        self.assertEqual(rt.eval("take(container(20,0,0), item(%d, 5))" % UC), "SKIP_ORIGINAL")          # id match
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(20,0,0), item(%d, 1))" % FILAMENT), "CALL_ORIGINAL")    # mismatch
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(30,0,0), item(%d, 1))" % FILAMENT), "SKIP_ORIGINAL")    # no ids: old
        b = self.blk(rt)
        self.assertEqual([e["ap"] for e in b["events"] if e["reason"] == "suppressed"], [7, 8])
        mm = [e for e in b["events"] if e["reason"] == "item_mismatch"]
        self.assertEqual([(e["ap"], e["item_id"], e["skipped"]) for e in mm], [(7, FILAMENT, False)])

    def test_container_hacking_node_rack_rule(self):
        rt = self.gate("{ containers = true }")
        NODE, OWNED, DECODE, FAM = 111111, 222222, 1585667794, 2943986455
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress',"
                   " vanilla_perk_ids = { %d, %d }, containers = {"
                   " { ap = 11, pos = { 40, 0, 0 }, item_ids = { %d }, perk_id = %d },"
                   " { ap = 12, pos = { 50, 0, 0 }, item_ids = { %d }, perk_id = %d },"
                   " { ap = 13, pos = { 60, 0, 0 }, item_ids = { %d }, perk_id = %d },"
                   " { ap = 14, pos = { 70, 0, 0 }, item_ids = { %d } } } })"
                   % (OWNED, DECODE, FAM, NODE, FAM, OWNED, FAM, DECODE, FAM))
        t = lambda x, p: rt.eval("take(container(%d,0,0), item(%d, 1, nil, %s))" % (x, FAM, p))
        self.assertEqual(t(40, NODE), "SKIP_ORIGINAL")                       # unowned node: suppressed
        rt.execute("T = T + 1")
        self.assertEqual(t(50, OWNED), "CALL_ORIGINAL")                      # owned node: vanilla
        rt.execute("T = T + 1")
        self.assertEqual(t(60, DECODE), "CALL_ORIGINAL")                     # Decode only vanilla when listed as owned
        rt.execute("T = T + 1")
        self.assertEqual(t(40, 999), "CALL_ORIGINAL")                        # other node swapped in: vanilla
        self.assertEqual(rt.eval("RG._internals.windows().container ~= nil"), False)   # POST closed it
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(40,0,0), item(%d, 1))" % FAM), "CALL_ORIGINAL")  # perk unreadable
        rt.execute("T = T + 1")
        self.assertEqual(t(70, OWNED), "SKIP_ORIGINAL")                      # key without perk_id: as before
        b = self.blk(rt)
        by = {}
        for e in b["events"]:
            by.setdefault(e["reason"], []).append(e)
        self.assertEqual([(e["ap"], e["perk_id"], e["skipped"]) for e in by["suppressed"]],
                         [(11, NODE, True), (14, OWNED, True)])
        self.assertEqual([(e["ap"], e["perk_id"]) for e in by["owned_vanilla"]], [(12, OWNED), (13, DECODE)])
        self.assertEqual([(e["ap"], e["perk_id"]) for e in by["perk_mismatch"]], [(11, 999)])
        self.assertEqual([e["ap"] for e in by["perk_unreadable"]], [11])

    def test_decode_node_suppressed_when_not_listed_vanilla(self):
        rt = self.gate("{ containers = true }")
        DECODE, FAM = 1585667794, 2943986455
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', vanilla_perk_ids = {},"
                   " containers = { { ap = 61, pos = { 60, 0, 0 }, item_ids = { %d }, perk_id = %d } } })" % (FAM, DECODE))
        self.assertEqual(rt.eval("take(container(60,0,0), item(%d, 1, nil, %d))" % (FAM, DECODE)), "SKIP_ORIGINAL")

    def test_container_perk_mismatch_keeps_window(self):
        rt = self.gate("{ containers = true }")
        FAM = 2943986455
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', containers = {"
                   " { ap = 11, pos = { 40, 0, 0 }, item_ids = { %d }, perk_id = 111111 } } })" % FAM)
        res = rt.eval("""(function()
          H:map('c', container(40,0,0)); H:map('a1', item(%d, 1, nil, 5)); H:map('a2', item(%d, 1, nil, 111111))
          local ac, pk = hook_of('acquireItems'), hook_of('pickDropItem')
          table.insert(H._storage_stack, {}); ac.pre({ 'ctx', 'c' })
          table.insert(H._storage_stack, {}); local v1 = pk.pre({ 'ctx', 'inv', 'a1', 'args' }); pk.post('RET')
          table.remove(H._storage_stack)
          table.insert(H._storage_stack, {}); local v2 = pk.pre({ 'ctx', 'inv', 'a2', 'args' }); pk.post('RET')
          table.remove(H._storage_stack)
          ac.post('RET'); table.remove(H._storage_stack)
          return tostring(v1) .. ',' .. tostring(v2) end)()""" % (FAM, FAM))
        self.assertEqual(res, "CALL_ORIGINAL,SKIP_ORIGINAL")

    # -- hacking-node replacement sub-mode (NODE_REPLACE_MODE) ----------------------------------------------------
    MH, FREEZE, DRAIN, DECODE, OBJ_SCAN, LIM = 3889127890, 911942583, 4063943238, 1585667794, 2544407042, 3553535700

    def node_gate(self, mode, owned):
        rt = self.gate("{ containers = true%s }" % ("" if mode is None else ", node_replace = '%s'" % mode),
                       keys=False)
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', vanilla_perk_ids = { %s },"
                   " containers = { { ap = 11, pos = { 40, 0, 0 }, item_ids = { 2943986455 }, perk_id = %d },"
                   " { ap = 13, pos = { 60, 0, 0 }, item_ids = { %d } } } })"
                   % (", ".join(str(p) for p in owned), self.MH, UC))
        return rt

    @staticmethod
    def expected_choice(key, perk, owned):
        h = 5381
        for ch in ("%s#%d" % (key, perk)).encode():
            h = (h * 33 + ch) % 2 ** 32
        return sorted(owned)[h % len(owned)]

    def node_events(self, rt):
        return [e for e in self.blk(rt)["events"] if e.get("perk_id") is not None]

    def test_node_replace_log_only_default_logs_choice_and_keeps_skip(self):
        owned = (self.FREEZE, self.DRAIN)
        for mode in (None, "log_only"):                                            # None = module default
            with self.subTest(mode=mode):
                rt = self.node_gate(mode, owned)
                self.assertEqual(rt.eval("RG._internals.NODE_REPLACE_MODE"), "log_only")
                self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH), "SKIP_ORIGINAL")
                self.assertEqual(rt.eval("LAST_PERK.__fields._PerkID"), self.MH)  # never written
                e = self.node_events(rt)[-1]
                self.assertEqual((e["reason"], e["skipped"], e["perk_id"], e["replace_candidate"]),
                                 ("suppressed", True, self.MH,
                                  self.expected_choice("pos:40.000,0.000,0.000", self.MH, owned)))
                self.assertNotIn("replaced_with_perk", e)
        rt = self.node_gate("off", owned)                                          # off: exactly today's event
        self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH), "SKIP_ORIGINAL")
        self.assertFalse({"replace_candidate", "replaced_with_perk", "replace_error"} & set(self.node_events(rt)[-1]))

    def test_node_replace_no_owned_node_keeps_skip(self):
        for owned in ((), (self.OBJ_SCAN, self.LIM), (self.MH,)):   # nothing / no node / only the picked one (owned)
            with self.subTest(owned=owned):
                rt = self.node_gate("log_only", owned)
                v = rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH)
                self.assertEqual(rt.eval("LAST_PERK.__fields._PerkID"), self.MH)
                e = self.node_events(rt)[-1]
                self.assertNotIn("replaced_with_perk", e)
                self.assertNotIn("replace_candidate", e)
                if owned == (self.MH,):                                            # owned node: vanilla, as before
                    self.assertEqual((v, e["reason"]), ("CALL_ORIGINAL", "owned_vanilla"))
                else:                                                              # skip -> runner's Luna placeholder
                    self.assertEqual((v, e["reason"], e["skipped"]), ("SKIP_ORIGINAL", "suppressed", True))

    def test_node_replace_not_a_node_item_is_logged_and_keeps_skip(self):
        cases = (("{ item_id = 629542793 }", "perk_item_id"),)
        for opts, err in cases:
            with self.subTest(err=err):
                rt = self.node_gate("log_only", (self.FREEZE,))
                self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d, %s))" % (self.MH, opts)),
                                 "SKIP_ORIGINAL")
                self.assertEqual(rt.eval("LAST_PERK.__fields._PerkID"), self.MH)
                e = self.node_events(rt)[-1]
                self.assertEqual((e["reason"], e["replace_candidate"], e["replace_error"]),
                                 ("suppressed", self.FREEZE, err))
                self.assertEqual(self.blk(rt)["counters"]["node_replaced"], 0)

    # -- unkeyed node drops of a pooled, not-owned node ---------------------------------------------------
    def unkeyed(self, perk, x=99, tn="app.DropActiveSkillContainerObject"):
        return ("(function() local c = container(%d,0,0,nil,nil,'%s'); c.__fields._ContainerHandle = Mock.typed_object("
                "{ _Item = Mock.typed_object({ _PerkID = %s }, 'app.PerkItemInfo') }, 'app.ContainerHandle'); return c end)()"
                % (x, tn, perk))

    def take_unkeyed(self, rt, perk, item_perk=None, x=99, tn="app.DropActiveSkillContainerObject"):
        rt.execute("UC1 = " + self.unkeyed(perk, x, tn))
        return rt.eval("take(UC1, node_item(1, %s))" % (perk if item_perk is None else item_perk))

    def test_unkeyed_node_drop_suppressed(self):
        owned = (self.FREEZE, self.DRAIN)
        rt = self.node_gate("log_only", owned)                    # MH pooled (keyed elsewhere) and not owned
        self.assertEqual(self.take_unkeyed(rt, self.MH), "SKIP_ORIGINAL")
        want = self.expected_choice("pos:99.000,0.000,0.000", self.MH, owned)
        self.assertEqual(rt.eval("LAST_PERK.__fields._PerkID"), self.MH)       # never written
        e = self.node_events(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e["ap"], e["replace_candidate"]), ("suppressed", True, None, want))
        rt = self.node_gate("log_only", (self.OBJ_SCAN,))            # no owned node: suppressed (no ap -> no check)
        self.assertEqual(self.take_unkeyed(rt, self.MH), "SKIP_ORIGINAL")
        e = self.node_events(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e.get("ap")), ("suppressed", True, None))

    def test_unkeyed_node_drop_stays_vanilla_when_not_pooled_owned_story_or_mismatch(self):
        rt = self.node_gate("log_only", (self.FREEZE,))
        self.assertEqual(self.take_unkeyed(rt, self.MH, x=90, tn="app.DropItemContainerObject"), "CALL_ORIGINAL")
        rt.execute("T = T + 1")
        self.assertEqual(self.take_unkeyed(rt, self.FREEZE, x=91), "CALL_ORIGINAL")      # owned
        rt.execute("T = T + 1")
        self.assertEqual(self.take_unkeyed(rt, self.DECODE, x=92), "CALL_ORIGINAL")      # not a pooled node perk
        rt.execute("T = T + 1")
        self.assertEqual(self.take_unkeyed(rt, self.LIM, x=93), "CALL_ORIGINAL")         # story perk
        rt.execute("T = T + 1")
        self.assertEqual(self.take_unkeyed(rt, self.MH, item_perk=self.DRAIN, x=94), "CALL_ORIGINAL")  # perk mismatch
        rt.execute("T = T + 1")
        rt.execute("UC1 = container(95,0,0,nil,nil,'app.DropActiveSkillContainerObject')")   # unreadable handle
        self.assertEqual(rt.eval("take(UC1, node_item(1, %d))" % self.MH), "CALL_ORIGINAL")

    def test_unkeyed_node_drop_same_inside_training_sim(self):
        rt = self.node_gate("log_only", (self.OBJ_SCAN,))
        self.assertEqual(self.take_unkeyed(rt, self.MH), "SKIP_ORIGINAL")

    def test_node_perk_ids_match_bundled_catalog(self):
        cat = json.loads((REPO / "worlds" / "pragmata" / "catalog.json").read_text(encoding="utf-8"))
        nodes = sorted(it["native"]["perk_selector_id"] for it in cat["items"] if it.get("family_type") == "hacking_node")
        rt = self.rt()
        self.assertEqual(sorted(rt.eval("RG._internals.NODE_PERK_IDS").values()), nodes)
        self.assertEqual(rt.eval("RG._internals.NODE_FAMILY"), 2943986455)

    # -- box-drop attribution (no time window) ---------------------------------------------------------------------
    BOX_AP, BOX_KEY = 110000000009, "pos:28.241,-10.283,101.973"

    def box_gate(self, **kw):
        rt = self.gate("{ containers = true }", **kw)
        rt.execute("BOXDRV = container(28.24,-10.28,101.97,nil,nil,'app.TreasureBoxPropDriver')")
        return rt

    @staticmethod
    def drop_lua(ctx, tn="app.DropPassiveSkillContainerObject", x=28.24):
        return "container(%s,-9.5,101.97,nil,%s,'%s')" % (x, "nil" if ctx is None else lua_bytes(ctx), tn)

    def box_events(self, rt, reason=None):
        return [e for e in self.blk(rt)["events"] if e["kind"] == "box" and (reason is None or e["reason"] == reason)]

    def test_treasure_box_drop_marked_and_withheld_at_any_time(self):
        rt = self.box_gate()
        rt.execute("D1 = %s; box_drop(BOXDRV, drop_go(D1))" % self.drop_lua(D1))
        (m,) = self.box_events(rt, "box_marked")
        self.assertEqual((m["key"], m["ap"], m["match"], m["skipped"], m["log_only"], m["type"], m["pos"]),
                         (guid(D1), self.BOX_AP, "drop_context", False, False, "app.DropPassiveSkillContainerObject",
                          self.BOX_KEY))
        self.assertNotIn("shared", m)                                 # no address readable in the mock: no evidence
        self.assertEqual(self.blk(rt)["box_link"], {"state": "armed", "blocker": None, "marks": 1})
        # an unrelated drop of the SAME item id (another ContextID), right after the box opened: vanilla
        self.assertEqual(rt.eval("take(%s, item(%d, 100))" % (self.drop_lua(D2), UC)), "CALL_ORIGINAL")
        # a pickDropItem outside any acquireItems window is never skipped (the old item-id path is gone)
        self.assertEqual(rt.eval("pick_alone(item(%d, 100))" % UC), "CALL_ORIGINAL")
        # 100 s later (and far away: position is not part of the match) the marked drop is still the box's drop
        rt.execute("T = T + 100; RG.poll(); D1.__fields.__gameobject.__fields.__transform.__fields.__vec3 = "
                   "Mock.vec3(300, 0, -40)")
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "SKIP_ORIGINAL")
        sup = [e for e in self.blk(rt)["events"] if e["reason"] == "suppressed"]
        self.assertEqual([(e["kind"], e["key"], e["ap"], e["match"], e["item_id"], e["qty"], e["skipped"]) for e in sup],
                         [("box", self.BOX_KEY, self.BOX_AP, "drop_context", UC, 100, True)])
        # one-shot: the mark is gone
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["counters"]["box_marked"], b["counters"]["box_unlinked"], b["counters"]["skipped"],
                          b["counters"]["window_expired"], b["box_link"]["marks"]), (1, 0, 1, 0, 0))

    def test_treasure_box_drop_item_mismatch_keeps_mark_weapon_to_rack(self):
        rt = self.box_gate()
        rt.execute("D1 = %s; box_drop(BOXDRV, drop_go(D1))" % self.drop_lua(D1, "app.DropFilamentContainerObject"))
        self.assertEqual(rt.eval("take(D1, item(%d, 1))" % FILAMENT), "CALL_ORIGINAL")   # not the box's item id
        self.assertEqual(self.box_events(rt, "item_mismatch")[0]["match"], "drop_context")
        self.assertEqual(self.blk(rt)["box_link"]["marks"], 1)                          # mark kept
        self.assertEqual(rt.eval("take(D1, item(0, 0, 1028629837))"), "CALL_ORIGINAL")  # weapon: the rack logic's
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(D1, item(%d, 4))" % UC), "SKIP_ORIGINAL")
        self.assertEqual(self.blk(rt)["box_link"]["marks"], 0)

    def test_treasure_box_unlinked_fails_closed(self):
        rt = self.box_gate()
        rt.execute("box_drop(BOXDRV, nil)")                                             # argument not convertible
        rt.execute("box_drop(BOXDRV, Mock.typed_object({}, 'via.GameObject'))")         # no drop container on it
        rt.execute("D3 = %s; box_drop(BOXDRV, drop_go(D3))" % self.drop_lua(None))      # container without ContextID
        rt.execute("WC = container(28.24,-9.5,101.97,nil,%s,'app.PropSpawnParam'); box_drop(BOXDRV, drop_go(WC))"
                   % lua_bytes(D2))                                                      # not a drop container type
        ev = self.box_events(rt)
        self.assertEqual([(e["reason"], e["key"], e["ap"], e["pos"], e["type"]) for e in ev],
                         [(r, self.BOX_KEY, self.BOX_AP, self.BOX_KEY, t) for r, t in (
                             ("box_no_drop_object", None), ("box_no_container", "via.GameObject"),
                             ("box_no_context", "app.DropPassiveSkillContainerObject"),
                             ("box_no_container", "via.GameObject"))])
        # unkeyed box position: no event, no mark
        rt.execute("box_drop(container(30,-10.28,101.97,nil,nil,'app.TreasureBoxPropDriver'), drop_go(%s))"
                   % self.drop_lua(D1))
        self.assertEqual(len(self.box_events(rt)), 4)
        for c in (self.drop_lua(D1), self.drop_lua(D2), "D3"):
            rt.execute("T = T + 1")
            self.assertEqual(rt.eval("take(%s, item(%d, 100))" % (c, UC)), "CALL_ORIGINAL")
        self.assertEqual(rt.eval("pick_alone(item(%d, 100))" % UC), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["counters"]["box_marked"], b["counters"]["box_unlinked"], b["counters"]["skipped"],
                          b["box_link"]["marks"]), (0, 4, 0, 0))

    def test_treasure_box_itemcore_fallback_and_shared_handle_evidence(self):
        rt = self.box_gate()
        # container not started yet: its _ItemCore is nil, the GameObject's own ItemCore carries the ContextID
        rt.execute("D4 = %s; CORE = Mock.typed_object({ _ContextID = ctxid(%s) }, 'app.ItemCore');"
                   " box_drop(BOXDRV, drop_go(D4, CORE))" % (self.drop_lua(None, "app.DropItemContainerObject"),
                                                             lua_bytes(D1)))
        # shared handle evidence: the driver's _DropItemData is (is not) the container's _ContainerHandle
        rt.execute("BOXDRV.__fields._DropItemData = addr_obj(Mock.typed_object({}, 'app.structure.ItemContainerData'), 77)")
        rt.execute("D5 = %s; D5.__fields._ContainerHandle = addr_obj(Mock.typed_object({}, 'x'), 77);"
                   " box_drop(BOXDRV, drop_go(D5))" % self.drop_lua(D2))
        rt.execute("D6 = %s; D6.__fields._ContainerHandle = addr_obj(Mock.typed_object({}, 'x'), 78);"
                   " box_drop(BOXDRV, drop_go(D6))" % self.drop_lua(D3))
        ev = self.box_events(rt, "box_marked")
        self.assertEqual([(e["key"], e.get("shared")) for e in ev], [(guid(D1), None), (guid(D2), True), (guid(D3), False)])
        rt.execute("D4.__fields._ItemCore = CORE")                                     # started by pickup time
        self.assertEqual(rt.eval("take(D4, item(%d, 100))" % UC), "SKIP_ORIGINAL")
        self.assertEqual(self.blk(rt)["box_link"]["marks"], 2)

    def test_treasure_box_mark_rechecked_against_current_key_file(self):
        rt = self.box_gate()
        rt.execute("D1 = %s; box_drop(BOXDRV, drop_go(D1))" % self.drop_lua(D1))
        nobox = KEYS.replace("SHUF", "{}").replace("pos = { 28.2406, -10.2826, 101.9729 },", "")
        otherap = KEYS.replace("SHUF", "{}").replace("ap = 110000000009", "ap = 110000000010")
        for doc in (nobox, otherap):
            rt.execute("keys(%s)" % doc)
            self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "CALL_ORIGINAL")
        rt.execute("keys(%s)" % KEYS.replace("SHUF", "{}"))
        rt.execute("KEYS_NOW = 1400; T = T + 2; RG.poll()")                            # stale key file: neutral
        self.assertEqual(self.blk(rt)["keys_error"], "written_at_stale")
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "CALL_ORIGINAL")
        rt.execute("KEYS_NOW = 1000; T = T + 2; RG.poll()")                            # runner back: still marked
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "SKIP_ORIGINAL")

    def test_treasure_box_marks_survive_runner_clear_and_are_capacity_bounded(self):
        rt = self.box_gate()
        rt.execute("D1 = %s; box_drop(BOXDRV, drop_go(D1)); RG.clear_windows('runner')" % self.drop_lua(D1))
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "SKIP_ORIGINAL")
        cap = rt.eval("RG._internals.BOX_MARK_CAP")
        self.assertEqual(cap, 256)
        rt.execute("CS = {}; for i = 1, %d do local b = {}; for j = 1, 16 do b[j] = (i * j + j) %% 256 end;"
                   " b[1], b[2] = i %% 256, math.floor(i / 256); CS[i] = container(28.24,-9.5,101.97,nil,b,"
                   "'app.DropItemContainerObject'); box_drop(BOXDRV, drop_go(CS[i])) end" % (cap + 1))
        self.assertEqual(self.blk(rt)["box_link"]["marks"], cap)
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(CS[1], item(%d, 100))" % UC), "CALL_ORIGINAL")   # oldest evicted
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(CS[%d], item(%d, 100))" % (cap + 1, UC)), "SKIP_ORIGINAL")

    def test_treasure_box_link_unverified_marks_nothing(self):
        rt = self.rt()
        rt.execute("sdk.typeof = nil; RG.configure({ containers = true }); ST = install()")
        rt.execute("keys(%s)" % KEYS.replace("SHUF", "{}"))
        rt.execute("BOXDRV = container(28.24,-10.28,101.97,nil,nil,'app.TreasureBoxPropDriver')")
        rt.execute("D1 = %s; box_drop(BOXDRV, drop_go(D1))" % self.drop_lua(D1))
        b = self.blk(rt)
        self.assertEqual(b["box_link"], {"state": "unverified", "blocker": "typeof_unavailable", "marks": 0})
        self.assertEqual([e["reason"] for e in b["events"] if e["kind"] == "box"], ["box_link_unverified"])
        self.assertEqual(rt.eval("take(D1, item(%d, 100))" % UC), "CALL_ORIGINAL")
        self.assertEqual(rt.eval("RG.status().box_link"), "unverified")

    def test_stale_or_missing_written_at_is_neutral(self):
        sp = lua_bytes(SPAWN)
        doc = ("{ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', %s containers = {"
               " { ap = 1, spawn_id = %s } } }" % ("%s", sp))
        for pre, err in (("written_at = 1000,", None), ("written_at = 600,", "written_at_stale"),
                         ("written_at = 699,", "written_at_stale"), ("written_at = 700,", None), ("written_at = 699.0,", "written_at_stale")):
            rt = self.gate("{ containers = true }", keys=False)
            rt.execute("keys(%s)" % (doc % pre))
            self.assertEqual(self.blk(rt)["keys_error"], err, pre)
        rt = self.gate("{ containers = true }", keys=False)
        rt.execute("NO_WRITTEN_AT = true; keys(%s)" % (doc % ""))
        self.assertEqual(self.blk(rt)["keys_error"], "written_at_missing")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (sp, UC)), "CALL_ORIGINAL")
        # ages out without the text changing (re-checked at the poll cadence)
        rt = self.gate("{ containers = true }", keys=False)
        rt.execute("keys(%s)" % (doc % "written_at = 1000,"))
        self.assertIsNone(self.blk(rt)["keys_error"])
        rt.execute("KEYS_NOW = 1400; T = T + 2; RG.poll()")
        self.assertEqual(self.blk(rt)["keys_error"], "written_at_stale")

    def test_unmatched_pre_clears_previous_window(self):
        sp = lua_bytes(SPAWN)
        rt = self.gate("{ containers = true }")
        # PRE without POST (lost POST): window stays open; an unmatched PRE then clears it
        rt.execute("H:map('c', container(0,0,0,%s)); hook_of('acquireItems').pre({ 'ctx', 'c' })" % sp)
        self.assertTrue(rt.eval("RG.container_window_open()"))
        rt.execute("H:map('c', container(900,900,900)); hook_of('acquireItems').pre({ 'ctx', 'c' })")
        self.assertFalse(rt.eval("RG.container_window_open()"))

    def test_invalid_or_absent_keys_suppress_nothing(self):
        sp = lua_bytes(SPAWN)
        for doc, err in (("{ schema = 'x', vanilla_rewards = 'suppress' }", "wrong_schema"),
                         ("{ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'vanilla_shuffle' }",
                          "vanilla_rewards_not_suppress"),
                         ("nil", "not_an_object")):
            rt = self.gate("{ containers = true }", keys=False)
            rt.execute("keys(%s)" % doc)
            self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (sp, UC)), "CALL_ORIGINAL", err)
            self.assertEqual(self.blk(rt)["keys_error"], err)
        rt = self.gate("{ containers = true }", keys=False)
        rt.execute("RG._internals.env({ open = function() return nil end }); RG.poll()")
        self.assertEqual(self.blk(rt)["keys_error"], "missing")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (sp, UC)), "CALL_ORIGINAL")

    def test_story_critical_and_key_items(self):
        sp = lua_bytes(SPAWN)
        rt = self.gate("{ containers = true }")
        for i, (acq, reason) in enumerate((("item(%d, 1)" % GEN_CHIP, "story_critical"),
                                           ("item(%d, 1)" % RED_GATE_KEY, "key_item_not_shuffled"),
                                           ("item(629542793, 1, nil, %d)" % LIM_ERASER, "story_ability"),
                                           ("item(%d, 1, 163051433)" % UC, "weapon_to_rack"))):
            rt.execute("T = T + 1")
            self.assertEqual(rt.eval("take(container(0,0,0,%s), %s)" % (sp, acq)), "CALL_ORIGINAL", reason)
            self.assertEqual(self.blk(rt)["events"][-1]["reason"], reason)
        b = self.blk(rt)
        self.assertEqual((b["counters"]["story_refused"], b["counters"]["weapon_to_rack"], b["counters"]["skipped"]),
                         (3, 1, 0))
        rt = self.gate("{ containers = true }", shuffled="{ %d }" % RED_GATE_KEY)
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 1))" % (sp, RED_GATE_KEY)), "SKIP_ORIGINAL")

    def test_primary_weapon_block_pulse_carbine_container(self):
        """PRIMARY WEAPON BLOCK: the Pulse Carbine drop of a keyed container whose item_ids list it is skipped only
        while primary_weapon_block is true; false / absent / unkeyed / another weapon -> weapon_to_rack (vanilla)."""
        PULSE = 1028629837
        rt = self.gate("{ containers = true }")

        def keyset(block):
            extra = "" if block is None else ", primary_weapon_block = %s" % block
            rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', containers = {"
                       " { ap = 122450926634, pos = { 49, 0, 40 }, item_ids = { %d } }, { ap = 9, pos = { 60, 0, 0 } } }"
                       "%s })" % (PULSE, extra))
            rt.execute("T = T + 1")
        keyset("true")
        self.assertEqual(rt.eval("take(container(49,0,40), item(%d, 1, %d))" % (PULSE, PULSE)), "SKIP_ORIGINAL")
        self.assertEqual(rt.eval("RG.primary_block(%d)" % PULSE), True)
        self.assertIsNone(rt.eval("RG.primary_block(163051433)"))
        e = self.blk(rt)["events"][-1]
        self.assertEqual((e["kind"], e["ap"], e["item_id"], e["skipped"], e["log_only"], e["reason"]),
                         ("container", 122450926634, PULSE, True, False, "primary_weapon_block"))
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(60,0,0), item(%d, 1, %d))" % (PULSE, PULSE)), "CALL_ORIGINAL")
        self.assertEqual(self.blk(rt)["events"][-1]["reason"], "weapon_to_rack")      # entry without the id: vanilla
        rt.execute("T = T + 1")
        self.assertEqual(rt.eval("take(container(49,0,40), item(%d, 1, 163051433))" % PULSE), "CALL_ORIGINAL")
        for block, want in (("false", False), (None, None)):
            keyset(block)
            self.assertEqual(rt.eval("take(container(49,0,40), item(%d, 1, %d))" % (PULSE, PULSE)), "CALL_ORIGINAL")
            self.assertEqual(self.blk(rt)["events"][-1]["reason"], "weapon_to_rack")
            self.assertEqual(rt.eval("RG.primary_block(%d)" % PULSE), want)

    def test_dedup_same_key(self):
        rt = self.gate("{ containers = true }")
        sp = lua_bytes(SPAWN)
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 1))" % (sp, FILAMENT)), "SKIP_ORIGINAL")
        rt.execute("T = T + 0.04")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 1))" % (sp, FILAMENT)), "SKIP_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["counters"]["skipped"], b["counters"]["dedup"]), (1, 1))
        self.assertEqual(len([e for e in b["events"] if e["skipped"]]), 1)

    def test_own_delivery_inside_window_and_runner_clear(self):
        rt = self.gate("{ containers = true }")
        sp = lua_bytes(SPAWN)
        rt.execute("rawset(_G, '__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__', { weapon_id = 1, t = 0 })")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (sp, UC)), "CALL_ORIGINAL")
        rt.execute("rawset(_G, '__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__', nil)")
        self.assertEqual(self.blk(rt)["counters"]["stale_window_cleared"], 1)
        # the session runner's executor clears through the _G key (window left open by a POST lost to a throw)
        rt.execute("H:map('c', container(0,0,0,%s)); hook_of('acquireItems').pre({ 'ctx', 'c' })" % sp)
        self.assertEqual(rt.eval("RG._internals.windows().container ~= nil"), True)
        self.assertEqual(rt.eval("_G.__PRAGMATA_AP_REWARD_GATE_V1__.clear_windows('delivery')"), 1)
        self.assertEqual(rt.eval("pick_alone(item(%d, 5))" % UC), "CALL_ORIGINAL")
        self.assertEqual(self.blk(rt)["counters"]["stale_window_cleared"], 2)

    def test_containers_need_both_host_hooks(self):
        rt = self.gate("{ containers = true }", hosts="{ container_acquire = true, pick_drop_item = false }")
        self.assertEqual(rt.eval("ST.containers"), "unverified")
        self.assertEqual(rt.eval("ST.containers_blocker"), "weapon_pickup_observer_hook_unarmed")
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (lua_bytes(SPAWN), UC)), "CALL_ORIGINAL")

    # -- flags off ----------------------------------------------------------------------------------------------------
    def test_all_flags_false_no_gate_hooks(self):
        rt = self.rt()
        rt.execute("ST = install()")
        self.assertEqual(rt.eval("RG.enabled()"), False)
        self.assertEqual(rt.eval("RG.install_attempted()"), False)
        for name in ("triggerProcess", "acquireItemMain", "applyReward", "acquireInventoryItemMain",
                     "setGetItemContextId", "openGiftResultUI"):
            self.assertEqual(rt.eval("hook_count('%s')" % name), 0, name)
        # host hooks carry no gate branch: acquireItems POST is the identity, pickDropItem stays vanilla
        self.assertEqual(rt.eval("take(container(0,0,0,%s), item(%d, 5))" % (lua_bytes(SPAWN), UC)), "CALL_ORIGINAL")
        self.assertEqual(rt.eval("rawget(_G, '__PRAGMATA_AP_REWARD_GATE_V1__') == nil"), True)
        # each kind alone hooks only its own targets
        rt = self.gate("{ props = true }", keys=False)
        self.assertEqual([rt.eval("hook_count('%s')" % n) for n in ("triggerProcess", "acquireItemMain", "applyReward",
                                                                      "acquireInventoryItemMain")], [1, 1, 0, 0])

    def test_entry_flags_default_false_one_line_each(self):
        entry = ENTRY.read_text(encoding="utf-8")
        for f in FLAGS:
            self.assertEqual(len(re.findall(r"^local %s = false\r?$" % f, entry, re.M)), 1, f)
        self.assertIn(b"\r\n", MODULE.read_bytes())
        mod = _code(MODULE)
        self.assertRegex(mod, r'local SIM_MISSION_ID_FIELD = "CurrentData"')
        self.assertRegex(mod, r"local REM_HANDIN_CALLER = nil")
        self.assertEqual(mod.count("pcall(S.sdk.hook"), 1)   # every gate hook goes through hook()

    # -- props --------------------------------------------------------------------------------------------------------
    def test_props_window_and_skip(self):
        rt = self.gate("{ props = true }")
        self.assertEqual(rt.eval("ST.props"), "armed")
        v = rt.eval("table.concat(prop_take(param(%s, 1, 1), { item(1001, 1), item(%d, 1), item(1002, 2) }), ',')"
                    % (lua_bytes(PROP), GEN_CHIP))
        self.assertEqual(v, "SKIP_ORIGINAL,CALL_ORIGINAL,SKIP_ORIGINAL")
        outside = "hook_of('acquireItemMain').pre({ 'ctx', 'inv', 'a1', nil })"
        self.assertEqual(rt.eval(outside), "CALL_ORIGINAL")                 # AP delivery outside a window
        v = rt.eval("table.concat(prop_take(param(%s, 1, 1), { item(1001, 1) }, 0.6), ',')" % lua_bytes(PROP))
        self.assertEqual(v, "CALL_ORIGINAL")                                 # expired window
        v = rt.eval("table.concat(prop_take(param(%s, 1, 1), { item(1001, 1) }), ',')" % lua_bytes(BOX))
        self.assertEqual(v, "CALL_ORIGINAL")                                 # unmapped prop guid
        b = self.blk(rt)
        self.assertEqual((b["counters"]["skipped"], b["counters"]["story_refused"], b["counters"]["window_expired"]),
                         (2, 1, 1))
        ev = [e for e in b["events"] if e["skipped"]]
        self.assertEqual({(e["kind"], e["key"], e["ap"], e["match"]) for e in ev},
                         {("prop", guid(PROP), A_PROP, "context_id")})

    def test_props_unverified_pin_not_armed(self):
        rt = self.gate("{ props = true }", trigger_pin="0x1457C7911")
        self.assertEqual(rt.eval("ST.props"), "unverified")
        self.assertEqual(rt.eval("ST.props_blocker"), "trigger_process_code_pointer")
        self.assertEqual(rt.eval("hook_count('triggerProcess') + hook_count('acquireItemMain')"), 0)
        rt = self.gate("{ props = true }", item_pin="0x1")
        self.assertEqual(rt.eval("ST.props_blocker"), "acquire_item_main_code_pointer")
        self.assertEqual(rt.eval("hook_count('triggerProcess') + hook_count('acquireItemMain')"), 0)

    def test_props_log_only_never_skips(self):
        rt = self.gate("{ props = true, props_log_only = true }")
        self.assertEqual(rt.eval("ST.props"), "log_only")
        self.assertEqual(rt.eval("hook_count('setGetItemContextId')"), 1)
        v = rt.eval("table.concat(prop_take(param(%s, 1001, 1), { item(1001, 1) }), ',')" % lua_bytes(PROP))
        self.assertEqual(v, "CALL_ORIGINAL")
        rt.execute("H:map('cx', ctxid(%s)); hook_of('setGetItemContextId').pre({ 'ctx', 'mdm', 'cx' })" % lua_bytes(PROP))
        b = self.blk(rt)
        self.assertEqual(b["counters"]["skipped"], 0)
        kinds = [(e["kind"], e["reason"], e["log_only"], e["skipped"]) for e in b["events"]]
        self.assertEqual(kinds, [("candidate", "prop_trigger", True, False), ("prop", "log_only", True, False),
                                 ("candidate", "set_get_item_context_id", True, False)])
        c = b["events"][0]
        self.assertEqual((c["type"], c["method"], c["in_flight"], c["key"], c["ap"], c["item_id"]),
                         ("app.GetItemSettings.Param", "app.GetItemSettings.Param.triggerProcess", True, guid(PROP),
                          A_PROP, 1001))

    # -- per-entry prop arming (world Red Gate Key cases sm72_055_10) --------------------------
    CASE = [0x12, 0x2A, 0xF0, 0xEC, 0x6D, 0x6E, 0x4B, 0x0B, 0x14, 0xD4, 0xE6, 0xF5, 0x3D, 0x28, 0x85, 0xD9]
    A_CASE = 151864461854

    def case_gate(self, cfg, entry=None, shuffled="{ %d }" % RED_GATE_KEY, written_at=None):
        rt = self.rt()
        rt.execute("RG.configure(%s)" % cfg)
        rt.execute("ST = install(nil)")
        if entry is None:
            entry = "{ ap = %d, guid = '%s', armed = true, item_ids = { %d } }" % (self.A_CASE, guid(self.CASE), RED_GATE_KEY)
        k = KEYS.replace("SHUF", shuffled).replace("props = { {", "props = { %s, {" % entry)
        if written_at is not None:
            k = k.replace("seed = 's',", "seed = 's', written_at = %d," % written_at)
        rt.execute("keys(%s)" % k)
        return rt

    def case_take(self, items):
        return "table.concat(prop_take(param(%s, %d, 1), { %s }), ',')" % (
            lua_bytes(self.CASE), RED_GATE_KEY, ", ".join("item(%d, 1)" % i for i in items))

    def test_props_entry_armed_skips_only_its_item_while_log_only(self):
        self.assertEqual(guid(self.CASE), "ecf02a12-6e6d-0b4b-14d4-e6f53d2885d9")
        rt = self.case_gate("{ props = true, props_log_only = true }")
        self.assertEqual(rt.eval("ST.props"), "log_only")
        self.assertEqual(rt.eval(self.case_take([RED_GATE_KEY, RED_GATE_KEY, 1001])),
                         # its key (dedup repeat too); other ids vanilla
                         "SKIP_ORIGINAL,SKIP_ORIGINAL,CALL_ORIGINAL")
        v = rt.eval("table.concat(prop_take(param(%s, 1001, 1), { item(1001, 1) }), ',')" % lua_bytes(PROP))
        self.assertEqual(v, "CALL_ORIGINAL")                                 # unarmed keyed prop stays log-only
        v = rt.eval("table.concat(prop_take(param(%s, %d, 1), { item(%d, 1) }), ',')"
                    % (lua_bytes(BOX), RED_GATE_KEY, RED_GATE_KEY))
        self.assertEqual(v, "CALL_ORIGINAL")                                 # unkeyed context guid
        self.assertEqual(rt.eval("hook_of('acquireItemMain').pre({ 'ctx', 'inv', 'a1', nil })"), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["keys_loaded"]["props"], b["keys_loaded"]["props_armed"], b["counters"]["skipped"],
                          b["counters"]["dedup"]), (2, 1, 1, 1))
        ev = [(e["key"], e.get("ap"), e["match"], e["item_id"], e["skipped"], e["log_only"], e["reason"])
              for e in b["events"] if e["kind"] == "prop"]
        self.assertEqual(ev, [(guid(self.CASE), self.A_CASE, "context_id", RED_GATE_KEY, True, False, "entry_armed"),
                              (guid(self.CASE), self.A_CASE, "context_id", 1001, False, False, "item_mismatch"),
                              (guid(PROP), A_PROP, "context_id", 1001, False, True, "log_only"),
                              (guid(BOX), None, "none", RED_GATE_KEY, False, True, "log_only")])
        # evidence kept per trigger
        self.assertEqual(len([e for e in b["events"] if e["reason"] == "prop_trigger"]), 3)

    def test_props_entry_armed_fail_safe(self):
        cfg, take = "{ props = true, props_log_only = true }", self.case_take([RED_GATE_KEY])
        rt = self.case_gate(cfg, shuffled="{}")                              # key not pooled -> refused, vanilla
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL")
        self.assertEqual([e["reason"] for e in self.blk(rt)["events"] if e["kind"] == "prop"], ["key_item_not_shuffled"])
        rt = self.case_gate(cfg, written_at=1000 - 301)                      # stale key file -> no keys -> vanilla
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["keys_error"], b["counters"]["skipped"]), ("written_at_stale", 0))
        g = guid(self.CASE)
        for entry in ("{ ap = %d, guid = '%s', armed = true }" % (self.A_CASE, g),                     # no item_ids
                      "{ ap = %d, guid = '%s', armed = true, item_ids = { %d, 1001 } }" % (self.A_CASE, g, RED_GATE_KEY),
                      "{ ap = %d, guid = '%s', armed = 1, item_ids = { %d } }" % (self.A_CASE, g, RED_GATE_KEY),
                      "{ ap = %d, guid = '%s', item_ids = { %d } }" % (self.A_CASE, g, RED_GATE_KEY)):
            rt = self.case_gate(cfg, entry)
            self.assertEqual(rt.eval(take), "CALL_ORIGINAL", entry)
            b = self.blk(rt)
            self.assertEqual((b["keys_loaded"]["props_armed"], b["counters"]["skipped"]), (0, 0), entry)
        self.assertEqual(list(rt.eval("RG._internals.PROP_ARMABLE_IDS").values()), [RED_GATE_KEY, self.HOLDER, 1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365])

    HOLDER, EXPANDER = 3940343410, 1931569026        # Cartridge Holder (GetItemSettings prop) / Storage Expander (not)

    def test_props_entry_armed_cartridge_holder_needs_pooled_item(self):
        cfg, g = "{ props = true, props_log_only = true }", guid(self.CASE)
        entry = "{ ap = %d, guid = '%s', armed = true, item_ids = { %d } }" % (self.A_CASE, g, self.HOLDER)
        take = "table.concat(prop_take(param(%s, %d, 1), { item(%d, 1) }), ',')" % (lua_bytes(self.CASE), self.HOLDER,
                                                                                     self.HOLDER)
        rt = self.case_gate(cfg, entry, shuffled="{ %d }" % self.HOLDER)
        self.assertEqual(rt.eval(take), "SKIP_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["keys_loaded"]["props_armed"], [e["reason"] for e in b["events"] if e["kind"] == "prop"]),
                         (1, ["entry_armed"]))
        rt = self.case_gate(cfg, entry, shuffled="{}")                       # holder not pooled -> vanilla
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL")
        self.assertEqual([e["reason"] for e in self.blk(rt)["events"] if e["kind"] == "prop"], ["not_shuffled"])
        rt = self.case_gate(cfg, "{ ap = %d, guid = '%s', armed = true, item_ids = { %d } }" % (self.A_CASE, g, self.EXPANDER),
                            # Storage Expander id: never armed in a GetItemSettings window
                            shuffled="{ %d }" % self.EXPANDER)
        self.assertEqual(rt.eval("table.concat(prop_take(param(%s, %d, 1), { item(%d, 1) }), ',')"
                                 % (lua_bytes(self.CASE), self.EXPANDER, self.EXPANDER)), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["keys_loaded"]["props_armed"], b["expander"]["armed"], b["counters"]["skipped"]), (1, 1, 0))

    # -- Storage Expander window (app.sm72_045_10PropDriver.onDemoTriggerEvent; header STORAGE EXPANDER) ---------------
    XP_G = [0x32, 0x08, 0x4E, 0xAB, 0xC9, 0x4A, 0x01, 0x07, 0x14, 0x3D, 0x4C, 0x12, 0xEF, 0x10, 0x92, 0xAD]
    A_XP, XP_POS = 152062358049, (-2.4822, 0.0099, 21.6848)

    def xp_gate(self, cfg, entry=None, shuffled=None, pin="0x144765910"):
        rt = self.rt()
        rt.execute("""
local t = Mock.simple_type('app.sm72_045_10PropDriver')
local m = Mock.hookable_method('onDemoTriggerEvent', false, { 'System.UInt32' }, 'System.Void', %s,
                               'app.sm72_045_10PropDriver')
function t:get_method(n) if n == 'onDemoTriggerEvent(System.UInt32)' or n == 'onDemoTriggerEvent' then return m end end
registry.types['app.sm72_045_10PropDriver'] = t
function driver(x, y, z, ctx)
  local tr = Mock.typed_object({ __vec3 = Mock.vec3(x, y, z) }, 'via.Transform')
  local go = Mock.typed_object({ __transform = tr }, 'via.GameObject')
  local core = ctx and Mock.typed_object({ _ContextID = ctxid(ctx) }, 'app.PropCore') or nil
  return Mock.typed_object({ __gameobject = go, Core = core }, 'app.sm72_045_10PropDriver')
end
function xp_take(d, items, trig)
  H:map('d', d)
  local hk, im = hook_of('onDemoTriggerEvent'), hook_of('acquireItemMain')
  hk.pre({ 'ctx', 'd', trig or 7 })
  local out = {}
  for i, a in ipairs(items) do H:map('x' .. i, a); out[i] = im.pre({ 'ctx', 'inv', 'x' .. i, nil }) end
  hk.post('RET')
  return table.concat(out, ',')
end""" % pin)
        rt.execute("RG.configure(%s)" % cfg)
        rt.execute("ST = install(nil)")
        if entry is None:
            entry = "{ ap = %d, guid = '%s', pos = { %r, %r, %r }, armed = true, item_ids = { %d } }" % (
                (self.A_XP, guid(self.XP_G)) + self.XP_POS + (self.EXPANDER,))
        if shuffled is None:
            shuffled = "{ %d }" % self.EXPANDER
        rt.execute("keys(%s)" % KEYS.replace("SHUF", shuffled).replace("props = { {", "props = { %s, {" % entry))
        return rt

    def xp_events(self, rt):
        return [(e["kind"], e["reason"], e.get("match"), e.get("ap"), e["skipped"], e["log_only"])
                for e in self.blk(rt)["events"] if e["reason"] != "prop_trigger"]

    def test_expander_log_only_logs_identity_and_would_skip_never_skips(self):
        rt = self.xp_gate("{ props = true, props_log_only = true, expander = 'log_only' }")
        self.assertEqual(self.blk(rt)["expander"], {"mode": "log_only", "state": "log_only", "blocker": None, "armed": 1, "quiet": 0})
        x, y, z = self.XP_POS
        v = rt.eval("xp_take(driver(%r, %r, %r, %s), { item(%d, 1), item(1001, 1) })"
                    % (x, y, z, lua_bytes(self.XP_G), self.EXPANDER))
        self.assertEqual(v, "CALL_ORIGINAL,CALL_ORIGINAL")                   # never skips; other ids: no event
        self.assertEqual(rt.eval("xp_take(driver(%r, %r, %r, nil), { item(%d, 1) })" % (x, y, z, self.EXPANDER)),
                         "CALL_ORIGINAL")                                     # no context id: position match
        self.assertEqual(rt.eval("xp_take(driver(0, 0, 0, nil), { item(%d, 1) })" % self.EXPANDER), "CALL_ORIGINAL")
        b = self.blk(rt)
        cand = [e for e in b["events"] if e["reason"] == "expander_trigger"]
        self.assertEqual((cand[0]["ctx"], cand[0]["pos"], cand[0]["trigger"], cand[0]["type"], cand[0]["method"]),
                         (guid(self.XP_G), "pos:-2.482,0.010,21.685", 7, "app.sm72_045_10PropDriver",
                          "app.sm72_045_10PropDriver.onDemoTriggerEvent"))
        self.assertEqual(self.xp_events(rt), [
            ("candidate", "expander_trigger", "context_id", self.A_XP, False, True),
            ("prop", "would_skip", "context_id", self.A_XP, False, True),
            ("candidate", "expander_trigger", "position", self.A_XP, False, True),
            ("prop", "would_skip", "position", self.A_XP, False, True),
            ("candidate", "expander_trigger", "none", None, False, True),
            ("prop", "no_key", "none", None, False, True)])
        self.assertEqual((b["counters"]["skipped"], b["state"]["props"]), (0, "log_only"))

    def test_expander_armed_skips_only_an_armed_shuffled_entry(self):
        cfg, x = "{ props = true, props_log_only = true, expander = 'armed' }", self.XP_POS
        take = "xp_take(driver(%r, %r, %r, %s), { item(%d, 1), item(1001, 1) })" % (
            x + (lua_bytes(self.XP_G), self.EXPANDER))
        rt = self.xp_gate(cfg)
        self.assertEqual(self.blk(rt)["expander"]["state"], "armed")
        self.assertEqual(rt.eval(take), "SKIP_ORIGINAL,CALL_ORIGINAL")
        self.assertEqual(rt.eval("hook_of('acquireItemMain').pre({ 'ctx', 'inv', 'x1', nil })"), "CALL_ORIGINAL")
        ev = [e for e in self.blk(rt)["events"] if e["kind"] == "prop"]
        self.assertEqual([(e["key"], e["ap"], e["item_id"], e["skipped"], e["log_only"], e["reason"]) for e in ev],
                         [(guid(self.XP_G), self.A_XP, self.EXPANDER, True, False, "expander_armed")])
        rt = self.xp_gate(cfg, shuffled="{}")                                 # not pooled -> vanilla
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL,CALL_ORIGINAL")
        self.assertEqual([r for _, r, *_ in self.xp_events(rt) if r != "expander_trigger"], ["not_shuffled"])
        rt = self.xp_gate(cfg, entry="{ ap = %d, guid = '%s' }" % (self.A_XP, guid(self.XP_G)))   # entry not armed
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL,CALL_ORIGINAL")
        self.assertEqual([r for _, r, *_ in self.xp_events(rt) if r != "expander_trigger"], ["entry_not_armed"])
        rt = self.xp_gate(cfg, shuffled="{ %d }" % self.EXPANDER)
        rt.execute("NO_WRITTEN_AT = true; KEYS_NOW = KEYS_NOW + 1000; keys(KEYDOC)")   # stale key file -> vanilla
        self.assertEqual(rt.eval(take), "CALL_ORIGINAL,CALL_ORIGINAL")

    def test_expander_nested_call_keeps_the_outer_window(self):
        rt = self.xp_gate("{ props = true, props_log_only = true, expander = 'armed' }")
        x, y, z = self.XP_POS
        rt.execute("H:map('d', driver(%r, %r, %r, %s)); H:map('d2', driver(0, 0, 0, nil)); H:map('x1', item(%d, 1))"
                   % (x, y, z, lua_bytes(self.XP_G), self.EXPANDER))
        rt.execute("hk = hook_of('onDemoTriggerEvent'); im = hook_of('acquireItemMain'); hk.pre({ 'ctx', 'd', 7 })")
        rt.execute("hk.pre({ 'ctx', 'd2', 8 }); hk.post('RET')")             # nested call opens / closes nothing
        self.assertEqual(rt.eval("RG._internals.windows().expander.ap"), self.A_XP)
        self.assertEqual(rt.eval("im.pre({ 'ctx', 'inv', 'x1', nil })"), "SKIP_ORIGINAL")   # rest of the outer call
        rt.execute("hk.post('RET')")
        self.assertEqual(rt.eval("RG._internals.windows().expander == nil"), True)     # outermost POST closed it
        self.assertEqual(len([e for e in self.blk(rt)["events"] if e["reason"] == "expander_trigger"]), 1)

    def test_expander_trigger_event_deduped_per_demo(self):
        rt = self.xp_gate("{ props = true, props_log_only = true }")
        x, y, z = self.XP_POS
        rt.execute("H:map('d', driver(%r, %r, %r, %s)); hk = hook_of('onDemoTriggerEvent')"
                   % (x, y, z, lua_bytes(self.XP_G)))
        rt.execute("for i = 1, 50 do hk.pre({ 'ctx', 'd', 7 }); hk.post('RET') end")   # per-frame calls, same prop
        cand = [e for e in self.blk(rt)["events"] if e["reason"] == "expander_trigger"]
        self.assertEqual(len(cand), 1)
        self.assertEqual(self.blk(rt)["expander"]["quiet"], 49)

    def test_expander_guards(self):
        rt = self.xp_gate("{ props = true, props_log_only = true }", pin="0x144765911")
        self.assertEqual((self.blk(rt)["expander"]["state"], self.blk(rt)["expander"]["blocker"]),
                         ("unverified", "on_demo_trigger_event_code_pointer"))
        self.assertEqual(rt.eval("hook_count('onDemoTriggerEvent')"), 0)
        rt = self.xp_gate("{ props = true, props_log_only = true, expander = 'off' }")
        self.assertEqual((self.blk(rt)["expander"]["state"], rt.eval("hook_count('onDemoTriggerEvent')")), ("off", 0))
        rt = self.xp_gate("{ containers = true }")                            # props kind off
        self.assertEqual((self.blk(rt)["expander"]["state"], rt.eval("hook_count('onDemoTriggerEvent')")), ("off", 0))
        rt = self.xp_gate("{ props = true, props_log_only = true }")          # an error disables only this window
        rt.execute("local f = sdk.to_managed_object; sdk.to_managed_object = function() error('boom') end; "
                   "XPV = hook_of('onDemoTriggerEvent').pre({ 'ctx', 'd', 7 }); sdk.to_managed_object = f")
        self.assertEqual(rt.eval("XPV"), "CALL_ORIGINAL")
        st = self.blk(rt)
        self.assertEqual((st["state"]["props"], st["expander"]["state"], st["expander"]["blocker"]),
                         ("log_only", "unverified", "hook_error"))
        self.assertEqual(rt.eval("RG._internals.windows().expander == nil"), True)

    def test_props_item_ids_restrict_the_armed_kind(self):
        rt = self.case_gate("{ props = true }", "{ ap = %d, guid = '%s', item_ids = { 1001 } }" % (self.A_CASE, guid(self.CASE)))
        self.assertEqual(rt.eval("ST.props"), "armed")
        self.assertEqual(rt.eval(self.case_take([1001, 1002])), "SKIP_ORIGINAL,CALL_ORIGINAL")
        self.assertEqual([e["reason"] for e in self.blk(rt)["events"] if e["kind"] == "prop"], ["suppressed", "item_mismatch"])

    # -- story REM 'Globe' (scripted st14_104 pickup = a GetItemSettings prop without a context id; item-keyed) ------
    GLOBE, A_SREM = 1449550544, 530000000001

    def srem_gate(self, cfg, key=True, shuffled=True, **kw):
        rt = self.rt(**kw)
        rt.execute("RG.configure(%s)" % cfg)
        rt.execute("ST = install(nil)")
        k = KEYS.replace("SHUF", ("{ %d }" % self.GLOBE) if shuffled else "{}")
        if key:
            k = k.replace("shuffled_item_ids", "story_rem = { ap = %d, item_id = %d }, shuffled_item_ids"
                          % (self.A_SREM, self.GLOBE))
        rt.execute("keys(%s)" % k)
        rt.execute("function globe(extra) local s = { slot(%d, 1) }; if extra then s[2] = slot(extra, 1) end "
                   "return Mock.typed_object({ _Items = Mock.array(s) }, 'app.GetItemSettings.Param') end" % self.GLOBE)
        return rt

    def test_the_globe_pickup_always_stays_vanilla(self):
        # 1449550544 is in STORY_ITEM_IDS: a key file that still carries story_rem and pools the Globe never skips it
        for cfg in ("{ props = true, props_log_only = true }", "{ props = true }"):
            rt = self.srem_gate(cfg)
            v = rt.eval("table.concat(prop_take(globe(1001), { item(%d, 1), item(1001, 1) }), ',')" % self.GLOBE)
            self.assertEqual(v, "CALL_ORIGINAL,CALL_ORIGINAL", cfg)
            b = self.blk(rt)
            self.assertEqual(b["counters"]["skipped"], 0, cfg)
            self.assertEqual(rt.eval("hook_of('acquireItemMain').pre({ 'ctx', 'inv', 'a1', nil })"), "CALL_ORIGINAL")
        self.assertIn(self.GLOBE, list(rt.eval("RG._internals.STORY_ITEM_IDS").values()))
        self.assertNotIn(self.GLOBE, list(rt.eval("RG._internals.KEY_ITEM_IDS").values()))

    # -- sims ---------------------------------------------------------------------------------------------------------
    def sim_events(self, rt):
        return [e for e in self.blk(rt)["events"] if e["kind"] == "sim"]

    def test_sims_armed_by_default_and_pinned(self):
        rt = self.gate("{ sims = true }")
        self.assertEqual((rt.eval("ST.sims"), rt.eval("ST.sims_blocker")), ("armed", None))
        self.assertEqual(rt.eval("hook_count('applyReward')"), 1)
        rt = self.gate("{ sims = true }", sim_pin="0x1447C1891")            # code pointer moved: not hooked
        self.assertEqual((rt.eval("ST.sims"), rt.eval("ST.sims_blocker")), ("unverified", "apply_reward_code_pointer"))
        self.assertEqual(rt.eval("hook_count('applyReward')"), 0)

    def test_sims_armed_keyed_once_unkeyed_vanilla(self):
        rt = self.gate("{ sims = true }")
        rt.execute("H:map('mm', mission(%d, 7, { slot(%d, 1), slot(%d, 200) }, { observer = %d }))"
                   % (SIM_ID, CABIN_COIN, FILAMENT, SIM_ID))
        # drained + original runs (goals marked paid by the game), nothing granted
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual((rt.eval("CLEARS"), rt.eval("H.ptr_map['mm']:get_field('rewardItems'):get_field('_size')")), (1, 0))
        rt.execute("H:map('m1', mission(%d, nil, { slot(%d, 50) }))" % (SIM_ID, FILAMENT))
        self.assertEqual(rt.eval("reward('m1')"), "CALL_ORIGINAL")                            # repeat: vanilla
        rt.execute("H:map('m2', mission(42, nil, { slot(%d, 1) }))" % CABIN_COIN)
        self.assertEqual(rt.eval("reward('m2')"), "CALL_ORIGINAL")                            # unmapped sim
        self.assertEqual(rt.eval("CLEARS"), 1)
        ev = self.sim_events(rt)
        cands = "current=%d;last=7;observer=%d" % (SIM_ID, SIM_ID)
        self.assertEqual([(e["key"], e["ap"], e["match"], e["item_id"], e["qty"], e["skipped"], e["log_only"], e["reason"],
                           e["candidates"]) for e in ev],
                         [(str(SIM_ID), A_SIM, "mission_id", CABIN_COIN, 1, True, False, "suppressed", cands),
                          (str(SIM_ID), A_SIM, "mission_id", FILAMENT, 200, True, False, "suppressed", cands),
                          (str(SIM_ID), A_SIM, "mission_id", None, None, False, False, "already_suppressed",
                           "current=%d;last=nil;observer=nil" % SIM_ID),
                          ("42", None, "none", None, None, False, False, "no_key", "current=42;last=nil;observer=nil")])
        c = self.blk(rt)["counters"]
        self.assertEqual((c["skipped"], c["vanilla_no_key"]), (1, 1))

    def test_sims_drain_failure_skips_call(self):
        for mode in ("fail", "ignored"):
            rt = self.gate("{ sims = true }")
            rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }, { clear = '%s' }))" % (SIM_ID, CABIN_COIN, mode))
            self.assertEqual(rt.eval("reward('mm')"), "SKIP_ORIGINAL", mode)
            self.assertEqual([e["reason"] for e in self.sim_events(rt)], ["suppressed_skip"], mode)
            # goals stay unpaid after a skip -> the one-shot is not spent, the next clear withholds again (no leak)
            self.assertEqual(rt.eval("reward('mm')"), "SKIP_ORIGINAL", mode)
            self.assertEqual([e["reason"] for e in self.sim_events(rt)], ["suppressed_skip"] * 2, mode)

    def test_sims_sticky_after_key_file_dropped_it(self):
        rt = self.gate("{ sims = true }", keys=False)
        rt.execute("sim_keys({ { ap = %d, mission_id = %d } })" % (A_SIM, SIM_ID))
        rt.execute("sim_keys({})")                         # runner sent the check before applyReward ran
        rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        ev = self.sim_events(rt)
        self.assertEqual([(e["ap"], e["match"], e["reason"], e["skipped"]) for e in ev],
                         [(A_SIM, "mission_id_sticky", "suppressed", True)])
        self.assertEqual(rt.eval("CLEARS"), 1)
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual(self.sim_events(rt)[-1]["reason"], "already_suppressed")
        # a never-listed sim stays vanilla; a new slot|seed scope forgets the sticky set
        rt = self.gate("{ sims = true }", keys=False)
        rt.execute("sim_keys({ { ap = %d, mission_id = %d } })" % (A_SIM, SIM_ID))
        rt.execute("sim_keys({}, 'other-seed')")
        rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual([e["reason"] for e in self.sim_events(rt)], ["no_key"])
        self.assertEqual(rt.eval("CLEARS"), 0)
        # no valid suppress key file at applyReward time -> vanilla, no event (sticky alone never suppresses)
        rt = self.gate("{ sims = true }", keys=False)
        rt.execute("sim_keys({ { ap = %d, mission_id = %d } })" % (A_SIM, SIM_ID))
        rt.execute("keys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'absent' })")
        rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual((self.sim_events(rt), rt.eval("CLEARS")), ([], 0))

    def test_sims_ambiguous_key_vanilla(self):
        for files in (["{ { ap = %d, mission_id = %d }, { ap = 460000000002, mission_id = %d } }" % (A_SIM, SIM_ID, SIM_ID)],
                      ["{ { ap = %d, mission_id = %d } }" % (A_SIM, SIM_ID), "{}",
                       "{ { ap = 460000000002, mission_id = %d } }" % SIM_ID]):
            rt = self.gate("{ sims = true }", keys=False)
            for f in files:
                rt.execute("sim_keys(%s)" % f)
            rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
            if len(files) == 3:                            # conflicting ap across files, then dropped: sticky = AMBIG
                rt.execute("sim_keys({})")
            self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL", files)
            self.assertEqual([e["reason"] for e in self.sim_events(rt)], ["ambiguous_key"], files)
            self.assertEqual(rt.eval("CLEARS"), 0, files)

    def test_sims_refusals_and_empty_rewards(self):
        # a story-critical / unshuffled key item in the rewards refuses the whole suppression
        rt = self.gate("{ sims = true }")
        rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1), slot(%d, 1) }))" % (SIM_ID, CABIN_COIN, RED_GATE_KEY))
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual((self.blk(rt)["counters"]["story_refused"], rt.eval("CLEARS")), (1, 0))
        # Shelter License Key (Armor Break)
        rt.execute("H:map('m3', mission(%d, nil, { slot(3018310814, 1) }))" % SIM_ID)
        self.assertEqual(rt.eval("reward('m3')"), "CALL_ORIGINAL")
        self.assertEqual(self.sim_events(rt)[-1]["reason"], "story_critical")
        # empty rewardItems: nothing to withhold, the one-shot is kept for a clear that pays something
        rt = self.gate("{ sims = true }")
        rt.execute("H:map('m0', mission(%d, nil, {}))" % SIM_ID)
        self.assertEqual(rt.eval("reward('m0')"), "CALL_ORIGINAL")
        rt.execute("H:map('mm', mission(%d, nil, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
        self.assertEqual(rt.eval("reward('mm')"), "CALL_ORIGINAL")
        self.assertEqual([e["reason"] for e in self.sim_events(rt)], ["no_reward_items", "suppressed"])
        self.assertEqual(rt.eval("CLEARS"), 1)
        # unreadable mission id -> vanilla + event
        rt.execute("H:map('mx', mission(nil, %d, { slot(%d, 1) }))" % (SIM_ID, CABIN_COIN))
        self.assertEqual(rt.eval("reward('mx')"), "CALL_ORIGINAL")
        self.assertEqual(self.sim_events(rt)[-1]["reason"], "mission_id_unreadable")

    # -- REM gift -----------------------------------------------------------------------------------------------------
    def test_rem_default_is_handin_window_mode(self):
        rt = self.gate("{ rem_gift = true }")
        self.assertEqual(rt.eval("ST.rem_gift"), "armed")
        self.assertEqual(rt.eval("ST.rem_gift_blocker"), None)
        self.assertEqual(rt.eval("hook_count('acquireInventoryItemMain')"), 1)
        self.assertEqual(rt.eval("hook_count('onGiftCutScenePlayEnd') + hook_count('openGiftResultUI')"), 2)
        self.assertEqual(rt.eval("hook_count('onMenuChangeAction') + hook_count('executeGift')"), 0)

    def handin(self, shuffled_all=True, **kw):
        rt = self.gate("{ rem_gift = true }", keys=False)
        k = KEYS.replace("SHUF", "{}")
        if shuffled_all:
            k = k.replace("shuffled_item_ids", "rem_all_in_slot = true, shuffled_item_ids")
        rt.execute("keys(%s)" % k)
        rt.execute("H:map('drv', Mock.typed_object({ GiftItem = %d }, 'app.Ch05000SafeRoomTalkDriver'))" % CABIN_COIN)
        rt.execute("E = hook_of('onGiftCutScenePlayEnd'); R = hook_of('openGiftResultUI')")
        rt.execute("INV = function(id) return hook_of('acquireInventoryItemMain').pre({ 'ctx', 'inv', id, 1, 0 }) end")
        return rt

    def test_rem_window_skips_first_coin_only(self):
        rt = self.handin()
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")        # outside any window (AP delivery)
        rt.execute("E.pre({ 'ctx', 'drv', 1 }); T = T + 0.002")
        self.assertEqual(rt.eval("INV(1977221562)"), "CALL_ORIGINAL")             # non-coin never skipped
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "SKIP_ORIGINAL")        # first coin = hand-in reward
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")        # second coin, same window
        rt.execute("R.pre({ 'ctx', 'drv', 1, 1 })")                                # window closed
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")
        rt.execute("E.pre({ 'ctx', 'drv', 1 }); R.pre({ 'ctx', 'drv', 1, 1 })")   # closed before any coin
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual(b["counters"]["skipped"], 1)
        e = [x for x in b["events"] if x["kind"] == "rem_gift"]
        self.assertEqual([(x["key"], x["match"], x["reason"], x["skipped"]) for x in e],
                         [("any_handin", "handin_window", "suppressed", True)])

    def test_rem_window_expiry_and_unkeyed(self):
        rt = self.handin()
        rt.execute("E.pre({ 'ctx', 'drv', 1 }); T = T + 1.2")
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")
        b = self.blk(rt)
        self.assertEqual((b["counters"]["skipped"], b["counters"]["window_expired"]), (0, 1))
        # not every REM hand-in location in the slot (or no key file) -> never skipped
        rt = self.handin(shuffled_all=False)
        rt.execute("E.pre({ 'ctx', 'drv', 1 })")
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")
        self.assertEqual(self.blk(rt)["events"][-1]["reason"], "rem_not_all_in_slot")
        rt = self.gate("{ rem_gift = true }", keys=False)
        rt.execute("H:map('drv', Mock.typed_object({}, 'app.Ch05000SafeRoomTalkDriver'))")
        rt.execute("hook_of('onGiftCutScenePlayEnd').pre({ 'ctx', 'drv', 1 })")
        self.assertEqual(rt.eval("hook_of('acquireInventoryItemMain').pre({ 'ctx', 'inv', %d, 1, 0 })" % CABIN_COIN),
                         "CALL_ORIGINAL")

    def test_rem_window_own_delivery_not_skipped(self):
        rt = self.handin()
        rt.execute("E.pre({ 'ctx', 'drv', 1 }); rawset(_G, '__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__', true)")
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")
        rt.execute("rawset(_G, '__PRAGMATA_AP_GRANT_CALL_ACTIVE_V1__', nil)")
        self.assertEqual(rt.eval("INV(%d)" % CABIN_COIN), "CALL_ORIGINAL")        # window cleared by the own delivery

    def test_rem_armed_caller_window_only(self):
        cfg = "{ rem_gift = true, rem_handin_caller = 'app.Ch05000SafeRoomTalkDriver.openGiftResultUI' }"
        rt = self.gate(cfg)
        self.assertEqual(rt.eval("ST.rem_gift"), "armed")
        inv = "hook_of('acquireInventoryItemMain').pre({ 'ctx', 'inv', %d, 1, 0 })" % CABIN_COIN
        self.assertEqual(rt.eval(inv), "CALL_ORIGINAL")                    # AP Cabin Coin delivery: no window
        rt.execute("H:map('drv', Mock.typed_object({ GiftItem = %d }, 'app.Ch05000SafeRoomTalkDriver'))" % REM_ID)
        rt.execute("R = hook_of('openGiftResultUI'); R.pre({ 'ctx', 'drv', 1, 1 })")
        self.assertEqual(rt.eval(inv), "SKIP_ORIGINAL")
        self.assertEqual(rt.eval(inv), "CALL_ORIGINAL")                    # one-shot per window
        rt.execute("R.post('RET')")
        rt.execute("R.pre({ 'ctx', 'drv', 1, 1 }); T = T + 0.6")
        self.assertEqual(rt.eval(inv), "CALL_ORIGINAL")                    # expired
        rt.execute("R.post('RET')")
        self.assertEqual(self.blk(rt)["counters"]["skipped"], 1)

    def test_rem_uses_popup_hook_when_popup_capture_on(self):
        cfg = "{ rem_gift = true, rem_handin_caller = 'app.Ch05000SafeRoomTalkDriver.openGiftResultUI' }"
        rt = self.rt()
        rt.execute("RG.configure(%s); PC.set_enabled(true); PC.try_install({ sdk = sdk })" % cfg)
        rt.execute("ST = install({ popup_enabled = true, popup_inventory = true })")
        self.assertEqual(rt.eval("ST.rem_gift"), "armed")
        self.assertEqual(rt.eval("hook_count('acquireInventoryItemMain')"), 1)   # ONE hook (popup's)
        rt.execute("keys(%s)" % KEYS.replace("SHUF", "{}"))
        rt.execute("H:map('drv', Mock.typed_object({ GiftItem = %d }, 'app.Ch05000SafeRoomTalkDriver'))" % REM_ID)
        rt.execute("R = hook_of('openGiftResultUI'); R.pre({ 'ctx', 'drv', 1, 1 })")
        inv = "hook_of('acquireInventoryItemMain').pre({ 'ctx', 'inv', %d, 1, 0 })" % CABIN_COIN
        self.assertEqual(rt.eval(inv), "SKIP_ORIGINAL")
        rt.execute("R.post('RET')")
        self.assertEqual(rt.eval("PC.block('b').events[1].kind"), "inventory_acquire_main")  # popup still records


# Spawn-time node display rewrite (NODE_DISPLAY_MODE): app.DropActiveSkillContainerObject.startDropItemEffect PRE.
NODE_SETUP = r"""
local function fdef(tn, td)
  local f = {}
  function f:is_static() return false end
  function f:get_type() return td or Mock.simple_type(tn) end
  return f
end
local function ntyp(name, methods, fields)
  local t = Mock.simple_type(name)
  function t:get_method(n) return (methods or {})[n] end
  function t:get_field(n) return (fields or {})[n] end
  return t
end
local function mdef(name, params, fn)
  local pts = {}
  for i, p in ipairs(params) do pts[i] = Mock.simple_type(p) end
  local m = {}
  function m:get_name() return name end
  function m:is_static() return false end
  function m:get_num_params() return #pts end
  function m:get_param_types() return pts end
  function m:call(this, ...) return fn(this, ...) end
  return m
end
local DA = 'app.DropActiveSkillContainerObject'
registry.types[DA] = ntyp(DA, { ['startDropItemEffect()'] =
  Mock.hookable_method('startDropItemEffect', false, {}, 'System.Void', NODE_PIN, DA) })
local acq_methods = {
  ['set_AcquisitionItemInfo(app.AcquisitionItemInfo)'] = mdef('set_AcquisitionItemInfo', { 'app.AcquisitionItemInfo' },
    function(this, v) if SET_ACQ_FAIL then error('setter failed') end; this.__fields.__acq = v end),
  ['get_AcquisitionItemInfo()'] = mdef('get_AcquisitionItemInfo', {}, function(this) return this.__fields.__acq end) }
if NO_ACQ_SETTER then acq_methods['set_AcquisitionItemInfo(app.AcquisitionItemInfo)'] = nil end
local item_td = ntyp('app.structure.ItemContainerData.ItemInfo', acq_methods,
                     { _PerkID = fdef('System.UInt32'), _ItemID = fdef('System.UInt32') })
registry.types['app.structure.ItemContainerData'] = ntyp('app.structure.ItemContainerData', {},
                                                         { _Item = fdef(nil, item_td) })
local holder_td = ntyp('app.WeaponInspectAreaTriggerHolder', {},
                       { _SkillID = fdef('System.UInt32'), _IsAcquired = fdef('System.Boolean') })
registry.types['app.WeaponInspectAreaTriggerHolder'] = holder_td
local DIC_FIELDS = { _ContainerHandle = fdef('app.structure.ItemContainerData'), _WeaponInspectArea = fdef(nil, holder_td) }
local dic = registry.types['app.DropItemContainerObject']
function dic:get_field(n) return DIC_FIELDS[n] end
-- a spawned node container: ItemContainerData._Item = ItemInfo (with the spawner's shared cache __acq) + prompt holder
function node_container(x, y, z, perk, opts)
  opts = opts or {}
  local tr = Mock.typed_object({ __vec3 = Mock.vec3(x, y, z) }, 'via.Transform')
  local go = Mock.typed_object({ __transform = tr }, 'via.GameObject')
  local acq = { shared = true }
  local info = Mock.typed_object({ _ItemID = opts.item_id or 2943986455, _PerkID = perk, _Count = 1, __acq = acq },
                                 'app.structure.ItemContainerData.ItemInfo')
  function info:set_field(n, v)
    if opts.perk_fail then error('set_field failed') end
    if not opts.perk_ignored then self.__fields[n] = v end
  end
  local holder = Mock.typed_object({ _SkillID = opts.skill or 0, _IsAcquired = false }, 'app.WeaponInspectAreaTriggerHolder')
  function holder:set_field(n, v) self.__fields[n] = v end
  local h = Mock.typed_object({ _Item = info }, 'app.structure.ItemContainerData')
  LAST_INFO, LAST_HOLDER, LAST_ACQ = info, holder, acq
  return Mock.typed_object({ __gameobject = go, _ContainerHandle = h, _WeaponInspectArea = holder }, DA)
end
function spawn(c) H:map('nc', c); return hook_of('startDropItemEffect').pre({ 'ctx', 'nc' }) end
MARKTEXT = nil
function nkeys(doc)
  KEYDOC = doc
  if doc.written_at == nil then doc.written_at = KEYS_NOW end
  KEYTEXT = (KEYTEXT or '') .. 'x'
  RG._internals.env({ open = function(p)
      local txt = KEYTEXT
      if p == RG._internals.NODE_MARKER_PATH then txt = MARKTEXT end
      if txt == nil then return nil end
      return { read = function() return txt end, close = function() end } end,
    json_load = function() return KEYDOC end, time = function() return KEYS_NOW end })
  T = T + 2
  RG.poll()
end
function markers(ids)
  MARKTEXT = '{"schema":"pragmata.node_markers/1","pending_node_perk_ids":[' .. table.concat(ids, ',') .. ']}'
  T = T + 2
  RG.poll()
end
ICONS = {}
FRAME_FNS = {}
re.on_frame = function(f) FRAME_FNS[#FRAME_FNS + 1] = f end
draw = { world_to_screen = function(v) LAST_V = v; return { x = 100, y = 50 } end }
Vector3f = { new = function(x, y, z) return { x = x, y = y, z = z } end }
function camera(x, y, z) CAM = container(x, y, z); sdk.get_primary_camera = function() return CAM end end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class NodeDisplay(unittest.TestCase):
    MH, FREEZE, DRAIN, OBJ_SCAN, CHAIN = 3889127890, 911942583, 4063943238, 2544407042, 3074270727
    KEY = "pos:40.000,0.000,0.000"

    def rt(self, mode=None, owned=(), pin="0x14098C6B0", pre="", node_markers=True):
        rt = Gate.rt(self)
        rt.execute(pre + NODE_SETUP.replace("NODE_PIN", pin))
        rt.execute("RG.configure({ containers = true%s%s })" % ("" if mode is None else ", node_display = '%s'" % mode,
                                                              "" if node_markers else ", node_markers = false"))
        rt.execute("ST = install(); RG._internals.node_icon(function(x, y) ICONS[#ICONS + 1] = { x, y } end)")
        rt.execute("nkeys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', vanilla_perk_ids = { %s },"
                   " containers = { { ap = 11, pos = { 40, 0, 0 }, item_ids = { 2943986455 }, perk_id = %d },"
                   " { ap = 13, pos = { 60, 0, 0 }, item_ids = { %d } } } })"
                   % (", ".join(str(p) for p in owned), self.MH, UC))
        return rt

    def blk(self, rt):
        return json.loads(rt.eval("block()"))

    def evs(self, rt, prefix="display_"):
        return [e for e in self.blk(rt)["events"] if str(e.get("reason")).startswith(prefix)]

    def test_log_only_default_logs_choice_writes_nothing_and_keeps_skip(self):
        owned = (self.FREEZE, self.DRAIN)
        rt = self.rt("log_only", owned=owned)                                              # source default is now armed
        self.assertEqual(rt.eval("RG._internals.NODE_DISPLAY_MODE"), "armed")
        self.assertEqual(rt.eval("ST.node_display"), "log_only")
        self.assertEqual(rt.eval("spawn(node_container(40, 0, 0, %d, { skill = %d }))" % (self.MH, self.MH)),
                         "CALL_ORIGINAL")
        self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.MH)                 # nothing written
        self.assertEqual(rt.eval("LAST_INFO.__fields.__acq == LAST_ACQ"), True)
        self.assertEqual(rt.eval("LAST_HOLDER.__fields._SkillID"), self.MH)
        e = self.evs(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e["log_only"], e["key"], e["ap"], e["perk_id"], e["replace_candidate"]),
                         ("display_candidate", False, True, self.KEY, 11, self.MH,
                          Gate.expected_choice(self.KEY, self.MH, owned)))
        self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH), "SKIP_ORIGINAL")  # today's
        self.assertEqual(self.blk(rt)["node_display"]["candidates"], 1)

    def test_armed_rewrites_display_and_grant_pickup_sends_x(self):
        owned = (self.FREEZE, self.DRAIN, self.OBJ_SCAN)                          # an ability: never chosen
        want = Gate.expected_choice(self.KEY, self.MH, (self.FREEZE, self.DRAIN))
        rt = self.rt("armed", owned)
        self.assertEqual(rt.eval("spawn(node_container(40, 0, 0, %d, { skill = %d }))" % (self.MH, self.MH)),
                         "CALL_ORIGINAL")
        self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), want)                    # hologram / prompt read this
        self.assertEqual(rt.eval("LAST_INFO.__fields.__acq == nil"), True)               # shared cache dropped
        self.assertEqual(rt.eval("LAST_ACQ.shared"), True)                               # spawner's object untouched
        self.assertEqual((rt.eval("LAST_HOLDER.__fields._SkillID"), rt.eval("LAST_HOLDER.__fields._IsAcquired")),
                         (want, True))
        e = self.evs(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e["log_only"], e["perk_id"], e["replace_candidate"], e["holder"]),
                         ("display_rewritten", False, False, self.MH, want, "patched"))
        # pickup of the rebuilt Y item: the original runs, X's location is reported (runner: check, no placeholder)
        self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % want), "CALL_ORIGINAL")
        e = self.evs(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e["log_only"], e["ap"], e["perk_id"], e["replaced_with_perk"]),
                         ("display_replaced", True, False, 11, self.MH, want))
        self.assertNotIn("adopted", e)
        b = self.blk(rt)
        self.assertEqual((b["counters"]["node_replaced"], b["counters"]["skipped"], b["node_display"]["rewritten"]),
                         (1, 0, 1))
        rt2 = self.rt("armed", tuple(reversed(owned)))                               # same key -> same choice
        rt2.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)
        self.assertEqual(rt2.eval("LAST_INFO.__fields._PerkID"), want)
        self.assertEqual(rt2.eval("LAST_HOLDER.__fields._SkillID"), 0)                   # not started: reads Y itself
        self.assertEqual(self.evs(rt2)[-1]["holder"], "not_started")

    # acquireItems -> TAKE -> convert 0x144f29e40 returns the
    # ItemInfo cache, else (node family 0xAF79AB17) a fresh AcquisitionItemInfo (ctor 0x140850e00) = {_ItemID, 1} +
    # PerkItemInfo {_ItemID, _PerkID}; node_drop = a spawned node container whose cache is a real pickup item.
    CONVERT = r"""
function convert(info)
  local f = info.__fields
  if f.__acq ~= nil then return f.__acq end
  if f._ItemID ~= 2943986455 then return nil end
  return Mock.typed_object({
    _ItemQuantityInfo = Mock.typed_object({ _ID = f._ItemID, _Quantity = 1 }, 'app.ItemQuantityInfo'),
    _PerkInfo = Mock.typed_object({ _ItemID = f._ItemID, _PerkID = f._PerkID }, 'app.PerkItemInfo') },
    'app.AcquisitionItemInfo')
end
function node_drop(x, y, z, perk, ctx)
  local c = node_container(x, y, z, perk)
  LAST_INFO.__fields.__acq = node_item(1, perk)
  if ctx then c.__fields._ItemCore = Mock.typed_object({ _ContextID = ctxid(ctx) }, 'app.ItemCore') end
  return c
end
"""

    def test_r2_unkeyed_node_drops_vanilla_rewritten_pickup_reports_x(self):
        # the Confuse grants were 8 UNKEYED DropActiveSkillContainerObject pickups (gate no_key);
        # the rewritten keyed container was never picked up and later respawned with X. Replay that sequence with the
        # pickup item built by the game's convert path from the SAME container's ItemInfo.
        owned = (self.FREEZE, self.DRAIN)
        want = Gate.expected_choice(self.KEY, self.MH, owned)
        rt = self.rt("armed", owned)
        rt.execute(self.CONVERT)
        rt.execute("K = node_drop(40, 0, 0, %d); spawn(K); KI = LAST_INFO" % self.MH)
        self.assertEqual(self.evs(rt)[-1]["reason"], "display_rewritten")
        self.assertEqual((rt.eval("KI.__fields.__acq == nil"), rt.eval("KI.__fields._PerkID")), (True, want))
        for i in range(2):                                           # unkeyed owned-node drops: vanilla, named
            rt.execute("D = node_drop(45, 0, %d, %d, %s); spawn(D)" % (i, want, lua_bytes(BOX)))
            self.assertEqual(rt.eval("take(D, convert(LAST_INFO))"), "CALL_ORIGINAL")
            e = self.blk(rt)["events"][-1]
            self.assertEqual((e["reason"], e["type"], e["key"], e["perk_id"], e["pos"], e["skipped"]),
                             ("no_key", "app.DropActiveSkillContainerObject", guid(BOX), want,
                              "pos:45.000,0.000,%d.000" % i, False))
        b = self.blk(rt)
        self.assertEqual((b["node_display"]["replaced"], b["node_display"]["rewrites"], b["counters"]["skipped"]),
                         (0, 1, 0))
        # the rewritten container's own pickup: fresh item {family, 1} + PerkInfo Y -> X's location, Y granted natively
        self.assertEqual(rt.eval("convert(KI).__fields._ItemQuantityInfo.__fields._Quantity"), 1)
        self.assertEqual(rt.eval("take(K, convert(KI))"), "CALL_ORIGINAL")
        e = self.evs(rt)[-1]
        self.assertEqual((e["reason"], e["skipped"], e["log_only"], e["ap"], e["key"], e["perk_id"], e["replaced_with_perk"]),
                         ("display_replaced", True, False, 11, self.KEY, self.MH, want))
        b = self.blk(rt)
        self.assertEqual((b["counters"]["node_replaced"], b["counters"]["skipped"], b["node_display"]["replaced"]),
                         (1, 0, 1))
        # respawn with the spawner's X while the owned set is unknown (r2 runner bug): stale RW unused -> skip
        rt.execute("nkeys({ schema = 'pragmata.suppress_keys/1', vanilla_rewards = 'suppress', vanilla_perk_ids = {},"
                   " containers = { { ap = 11, pos = { 40, 0, 0 }, item_ids = { 2943986455 }, perk_id = %d } } });"
                   " T = T + 6" % self.MH)
        rt.execute("K2 = node_drop(40, 0, 0, %d); spawn(K2)" % self.MH)
        self.assertEqual(self.evs(rt)[-1]["reason"], "display_no_owned")
        self.assertEqual(rt.eval("take(K2, convert(LAST_INFO))"), "SKIP_ORIGINAL")
        e = self.blk(rt)["events"][-1]
        self.assertEqual((e["reason"], e["skipped"], e["perk_id"]), ("suppressed", True, self.MH))
        self.assertNotIn("replaced_with_perk", e)

    def test_armed_no_owned_owned_x_and_non_node_stay_untouched(self):
        for owned, pick, reason in (((), "SKIP_ORIGINAL", "display_no_owned"),
                                    ((self.OBJ_SCAN,), "SKIP_ORIGINAL", "display_no_owned"),
                                    ((self.MH, self.FREEZE), "CALL_ORIGINAL", None)):   # owned X: vanilla, no event
            with self.subTest(owned=owned):
                rt = self.rt("armed", owned)
                rt.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)
                self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.MH)
                self.assertEqual(rt.eval("LAST_INFO.__fields.__acq == LAST_ACQ"), True)
                self.assertEqual([e["reason"] for e in self.evs(rt)], [reason] if reason else [])
                self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH), pick)
        rt = self.rt("armed", (self.FREEZE,))
        for c in ("node_container(40, 0, 0, %d, { item_id = 629542793 })" % self.MH,   # other family id
                  "node_container(60, 0, 0, %d)" % self.MH,                            # keyed, not a node key
                  "node_container(45, 0, 0, %d)" % self.MH):                           # unkeyed node drop
            rt.eval("spawn(%s)" % c)
            self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.MH, c)
            self.assertEqual(rt.eval("LAST_INFO.__fields.__acq == LAST_ACQ"), True, c)
        self.assertEqual(self.evs(rt), [])

    def test_armed_failures_never_leave_y_with_x_cache(self):
        for opts, pre, err, perk_after, cache_kept in (
                ("{}", "SET_ACQ_FAIL = true\n", "cache_clear_failed", None, True),
                ("{ perk_ignored = true }", "", "readback", None, False),
                ("{ perk_fail = true }", "", "set_failed", None, False)):
            with self.subTest(err=err):
                rt = self.rt("armed", (self.FREEZE,), pre=pre)
                rt.eval("spawn(node_container(40, 0, 0, %d, %s))" % (self.MH, opts))
                self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.MH)
                self.assertEqual(rt.eval("LAST_INFO.__fields.__acq == LAST_ACQ"), cache_kept)
                e = self.evs(rt)[-1]
                self.assertEqual((e["reason"], e["replace_error"]), ("display_failed", err))
                self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH), "SKIP_ORIGINAL")
                self.assertEqual(self.blk(rt)["node_display"]["failed"], 1)
        rt = self.rt("armed", (self.FREEZE,), pre="NO_ACQ_SETTER = true\n")      # cache clear unverified: log only
        self.assertEqual((rt.eval("ST.node_display"), rt.eval("ST.node_display_blocker")),
                         ("log_only", "item_info_cache_unverified"))
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)
        self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.MH)
        self.assertEqual(self.evs(rt)[-1]["reason"], "display_candidate")

    def test_off_and_pin_mismatch_hook_nothing(self):
        rt = self.rt("off", (self.FREEZE,))
        self.assertEqual((rt.eval("ST.node_display"), rt.eval("hook_count('startDropItemEffect')")), ("off", 0))
        self.assertEqual((rt.eval("#FRAME_FNS"), rt.eval("ST.node_markers")), (0, "off"))
        rt = self.rt("armed", (self.FREEZE,), pin="0x14098C6C0")
        self.assertEqual((rt.eval("ST.node_display"), rt.eval("ST.node_display_blocker")),
                         ("unverified", "start_drop_item_effect_code_pointer"))
        self.assertEqual(rt.eval("hook_count('startDropItemEffect')"), 0)
        self.assertEqual(rt.eval("ST.containers"), "armed")                        # the pickup gate is unaffected

    def test_adopts_owned_node_at_pending_x_spot_only(self):
        rt = self.rt("armed", (self.FREEZE, self.DRAIN))
        rt.execute("markers({ %d })" % self.MH)
        # e.g. rewrite persisted across a restart
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.DRAIN)
        self.assertEqual(rt.eval("LAST_INFO.__fields._PerkID"), self.DRAIN)       # nothing written
        self.assertEqual(self.evs(rt)[-1]["reason"], "display_adopted")
        self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % self.DRAIN), "CALL_ORIGINAL")
        e = self.evs(rt)[-1]
        self.assertEqual((e["reason"], e["perk_id"], e["replaced_with_perk"], e["adopted"]),
                         ("display_replaced", self.MH, self.DRAIN, True))
        for mk, perk in (("{}", self.DRAIN), ("{ %d }" % self.MH, self.CHAIN)):   # X not pending / node not owned
            with self.subTest(mk=mk, perk=perk):
                rt = self.rt("armed", (self.FREEZE, self.DRAIN))
                rt.execute("markers(%s)" % mk)
                rt.eval("spawn(node_container(40, 0, 0, %d))" % perk)
                self.assertEqual(self.evs(rt), [])
                self.assertEqual(rt.eval("take(container(40,0,0), node_item(1, %d))" % perk), "CALL_ORIGINAL")
                self.assertEqual(self.blk(rt)["events"][-1]["reason"], "perk_mismatch")

    def test_adoption_works_with_markers_unarmed(self):
        rt = self.rt("armed", (self.FREEZE, self.DRAIN), node_markers=False)     # NODE_MARKERS off: nothing draws
        rt.execute("markers({ %d })" % self.MH)
        nd = self.blk(rt)["node_display"]
        self.assertNotEqual(nd["markers"], "armed")
        self.assertEqual(nd["marker_file"], "ok")                                # pending file still loaded
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.DRAIN)
        self.assertEqual(self.evs(rt)[-1]["reason"], "display_adopted")
        self.assertEqual(rt.eval("#ICONS"), 0)

    def test_markers_drawn_for_pending_unowned_untaken_keyed_nodes(self):
        rt = self.rt(None, (self.FREEZE,))                                        # log_only: markers still drawn
        self.assertEqual(rt.eval("ST.node_markers"), "armed")
        self.assertEqual(rt.eval("#FRAME_FNS"), 1)                               # registered once, by configure
        rt.execute("markers({ %d, 5 }); camera(41, 0, 0)" % self.MH)
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)

        def frame():
            rt.execute("ICONS = {}; T = T + 0.1; RG.poll(); FRAME_FNS[1]()")
            return rt.eval("#ICONS")
        self.assertEqual(frame(), 1)
        self.assertEqual((rt.eval("ICONS[1][1]"), rt.eval("ICONS[1][2]")), (87, 37))
        self.assertEqual((rt.eval("LAST_V.x"), rt.eval("LAST_V.y"), rt.eval("LAST_V.z")),
                         (40, rt.eval("RG._internals.NODE_MARKER_LIFT"), 0))
        b = self.blk(rt)["node_display"]
        self.assertEqual((b["markers"], b["marker_file"], b["pending"], b["drawn"], b["instances"]), ("armed", "ok", 2, 1, 1))
        rt.execute("camera(80, 0, 0)")
        self.assertEqual(frame(), 0)                                               # out of range
        rt.execute("camera(41, 0, 0); markers({ 5 })")
        self.assertEqual(frame(), 0)                                               # X's check sent
        rt.execute("markers({ %d })" % self.MH)
        self.assertEqual(frame(), 1)
        rt.eval("take(container(40,0,0), node_item(1, %d))" % self.MH)
        self.assertEqual(frame(), 0)                                               # picked up
        rt = self.rt(None, (self.MH,))                                            # owned X: no marker
        rt.execute("markers({ %d }); camera(41, 0, 0)" % self.MH)
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)
        rt.execute("T = T + 0.1; RG.poll(); RG.frame()")
        self.assertEqual(rt.eval("#ICONS"), 0)
        rt = self.rt(None, (self.FREEZE,))                                        # no marker file: none drawn
        rt.execute("camera(41, 0, 0)")
        rt.eval("spawn(node_container(40, 0, 0, %d))" % self.MH)
        rt.execute("T = T + 2; RG.poll(); RG.frame()")
        self.assertEqual((rt.eval("#ICONS"), self.blk(rt)["node_display"]["marker_file"]), (0, "missing"))

    def test_parse_node_markers(self):
        rt = self.rt(None, ())
        pm = "(function() local s, n = RG.parse_node_markers(%s); return s ~= nil and n or -1 end)()"
        self.assertEqual(rt.eval(pm % repr('{"schema":"pragmata.node_markers/1","pending_node_perk_ids":[1, 2, 2]}')), 2)
        self.assertEqual(rt.eval(pm % repr('{"schema":"pragmata.node_markers/1","pending_node_perk_ids":[]}')), 0)
        for bad in ('{"schema":"x","pending_node_perk_ids":[1]}', '{"schema":"pragmata.node_markers/1"}',
                    '{"schema":"pragmata.node_markers/1","pending_node_perk_ids":[1.5]}',
                    '{"schema":"pragmata.node_markers/1","pending_node_perk_ids":[-1]}'):
            self.assertEqual(rt.eval(pm % repr(bad)), -1, bad)


if __name__ == "__main__":
    unittest.main()
