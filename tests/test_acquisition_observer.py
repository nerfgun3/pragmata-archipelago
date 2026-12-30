"""test_acquisition_observer.py -- static + mocked-SDK checks for the acquisition-hook observer
(lua/autorun/pragmata_ap/acquisition_observer.lua), which is disabled by default.

Mocked SDK only (tests/lua/mock_sdk.lua via Lupa): covers module logic and the strict `pragmata.acquisitions/2`
JSON shape, not the live hooks, positions or build pin.

Run:  python -I -m unittest discover -s tests -p test_acquisition_observer.py
"""

import json
import pathlib
import re
import unittest

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover - environment gate
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
MODULE = LUA_SRC / "pragmata_ap" / "acquisition_observer.lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"
OBSERVER = LUA_SRC / "pragmata_ap" / "observer.lua"

BLOCK_KEYS = ["schema", "enabled", "known", "truncated", "boot_id", "next_aseq",
              "spawn_id_ready", "spawn_read_errors", "spawn_read_reasons", "events"]
EVENT_KEYS = ["aseq", "kind", "method", "game_timestamp", "position", "position_source",
              "phase", "is_playable", "scene_hashes", "object_type", "items", "spawn_id"]
SCHEMA = "pragmata.acquisitions/2"
# 16 raw System.Guid bytes (mData1/2/3 little-endian) and their canonical rendering.
SPAWN_BYTES = [0x88, 0xBF, 0x4A, 0xFF, 0x34, 0x12, 0x78, 0x56,
               0x9A, 0xBC, 0xDE, 0xF0, 0x01, 0x23, 0x45, 0x67]
SPAWN_ID = "ff4abf88-1234-5678-9abc-def001234567"


def _code(path):
    """Lua source with comments removed (block comments, then line comments)."""
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


class StaticChecks(unittest.TestCase):
    def test_default_off_flag(self):
        mod, entry = _code(MODULE), _code(ENTRY)
        self.assertRegex(mod, r"local _enabled\s*=\s*false")
        self.assertRegex(entry, r"local ACQUISITION_OBSERVER_ENABLED\s*=\s*false")
        self.assertIn("acquisition_observer.set_enabled(ACQUISITION_OBSERVER_ENABLED)", entry)
        for path in (ENTRY, OBSERVER, MODULE):
            self.assertNotRegex(_code(path), r"acquisition_observer\.set_enabled\(\s*true")

    def test_no_setter_grant_or_acquire_calls(self):
        mod = _code(MODULE)
        self.assertEqual(re.findall(r"set_\w+", mod), ["set_enabled"])
        self.assertIn("function M.set_enabled", mod)
        for bad in ("SKIP_ORIGINAL", "grant", "unlock", "create_instance", "io.",
                    "os.remove", "os.rename", "set_field", "write_"):
            self.assertNotIn(bad, mod)
        # 'acquire' appears ONLY as the hooked target's name/signature literals and
        # the event kind label -- never as a call.
        rest = (mod.replace('"acquireItems()"', "").replace('"acquireItems"', "")
                .replace("container_acquire", ""))
        self.assertNotRegex(rest, r"(?i)acquire")

    def test_pcall_wrapping_and_caps(self):
        mod = _code(MODULE)
        self.assertRegex(mod, r"local RING_CAP\s*=\s*64\b")
        self.assertRegex(mod, r"local RATE_MAX\s*=\s*8\b")
        pre = mod[mod.index("local function make_pre"):mod.index("local function post_identity")]
        self.assertIn("pcall(record", pre)
        self.assertIn("return _call_original", pre)
        self.assertRegex(mod, r"local function post_identity\(retval\)\s*return retval\s*end")
        for fn in ("function M.try_install", "function M.sample_context", "function M.block"):
            body = mod[mod.index(fn):]
            self.assertIn("pcall(", body[:body.index("\nend")])

    def test_schema_keys_in_source(self):
        mod = _code(MODULE)
        self.assertIn('"%s"' % SCHEMA, mod)
        self.assertIn('"pre_call_gameobject_transform"', mod)
        for key in BLOCK_KEYS + EVENT_KEYS:
            self.assertIn('"%s"' % key, mod)


SETUP = r"""
Mock = require('mock_sdk')
H = Mock.hook_harness()
registry = { types = {}, singletons = {}, hook = H }
local function typ(name, methods)
  local t = Mock.simple_type(name)
  function t:get_method(n) return methods[n] end
  return t
end
local fn = PIN_OVERRIDE
registry.types['app.DropItemContainerObject'] = typ('app.DropItemContainerObject',
  { ['acquireItems()'] = Mock.hookable_method('acquireItems', false, {}, 'System.Void', fn) })
registry.types['app.TreasureBoxPropDriver'] = typ('app.TreasureBoxPropDriver',
  { ['onItemDropEvent(via.GameObject)'] = Mock.hookable_method('onItemDropEvent', false,
      {'via.GameObject'}, 'System.Void', nil, 'app.TreasureBoxPropDriver') })
-- Spawn-id read path: metadata-checkable AND callable getters (mock-only stand-ins
-- for via.GameObject.getComponent(System.Type) and via.Transform.get_Parent()).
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
registry.types['via.Component'] = typ('via.Component',
  { ['get_GameObject()'] = Mock.pos_getter('get_GameObject', 'via.GameObject', '__gameobject') })
registry.types['via.GameObject'] = typ('via.GameObject',
  { ['get_Transform()'] = Mock.pos_getter('get_Transform', 'via.Transform', '__transform'),
    ['getComponent(System.Type)'] = meta_method('getComponent', { 'System.Type' }, function(this, t)
      if t == nil or t.__systype ~= 'app.PropSpawnParam' then return nil end
      local c = this:get_field('__spawn')
      if c == 'RAISE' then error('getComponent raised') end
      return c
    end) })
registry.types['via.Transform'] = typ('via.Transform',
  { ['get_Position()'] = Mock.pos_getter('get_Position', 'via.vec3', '__vec3'),
    ['get_Parent()'] = meta_method('get_Parent', {}, function(this) return this:get_field('__parent') end) })
Mock.install(registry)
if not NO_TYPEOF then sdk.typeof = function(n) return { __systype = n } end end
T = 100.0
os.clock = function() return T end
EP = require('pragmata_ap')
AO = require('pragmata_ap.acquisition_observer')
O = require('pragmata_ap.observer')
function obj(tn, x, y, z) return Mock.container(tn, 1, nil, { position = { x = x, y = y, z = z } }) end
function spawn_param(bytes, tn)
  return Mock.typed_object({ _ID = bytes and Mock.guid(bytes) or nil }, tn or 'app.PropSpawnParam')
end
-- Attach `comp` to the container's GameObject (depth 0) or to its depth-th ancestor.
function with_spawn(o, comp, depth)
  local go = o.__fields.__gameobject
  local tr = go.__fields.__transform
  for _ = 1, (depth or 0) do
    local pgo = Mock.typed_object({}, 'via.GameObject')
    local ptr = Mock.typed_object({ __gameobject = pgo }, 'via.Transform')
    pgo.__fields.__transform = ptr
    tr.__fields.__parent = ptr
    go, tr = pgo, ptr
  end
  go.__fields.__spawn = comp
  return o
end
function fire(which, o) H:map('p', o); return H:fire({ 'ctx', 'p' }, 'RET', which) end
function enc(b) return EP._json_encode(b) end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class MockedBehaviour(unittest.TestCase):
    def rt(self, pin="nil", typeof=True):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src = str(LUA_SRC).replace("\\", "/")
        tst = str(LUA_TEST).replace("\\", "/")
        rt.execute('package.path = "%s/?.lua;%s/?.lua;" .. package.path' % (src, tst))
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("NO_TYPEOF = %s" % ("false" if typeof else "true"))
        rt.execute(SETUP.replace("PIN_OVERRIDE", pin))
        return rt

    def armed(self, typeof=True):
        rt = self.rt(typeof=typeof)
        rt.execute("AO.set_enabled(true); st = AO.try_install({ sdk = sdk })")
        self.assertEqual(rt.eval("st.state"), "armed")
        self.assertEqual(rt.eval("H.hook_calls"), 2)
        return rt

    def block(self, rt):
        return json.loads(rt.eval("enc(AO.block('boot-1'))"))

    def test_disabled_by_default_snapshot_omits_block(self):
        rt = self.rt()
        self.assertFalse(rt.eval("AO.enabled()"))
        self.assertIsNone(rt.eval("O.build_snapshot().acquisitions"))
        rt.execute("st = AO.try_install({ sdk = sdk })")
        self.assertEqual(rt.eval("H.hook_calls"), 0)
        self.assertEqual(self.block(rt), {
            "schema": SCHEMA, "enabled": False, "known": False,
            "truncated": False, "boot_id": "boot-1", "next_aseq": 0,
            "spawn_id_ready": False, "spawn_read_errors": 0, "spawn_read_reasons": {}, "events": []})

    def test_enabled_snapshot_carries_block_before_install(self):
        rt = self.rt()
        rt.execute("AO.set_enabled(true)")
        snap = json.loads(rt.eval("enc(O.build_snapshot())"))
        b = snap["acquisitions"]
        self.assertEqual(list(b), BLOCK_KEYS)
        self.assertEqual(b["boot_id"], snap["boot_id"])
        self.assertTrue(b["enabled"])
        self.assertFalse(b["known"])

    def test_event_schema_allowlist_and_vanilla_passthrough(self):
        rt = self.armed()
        rt.execute("AO.sample_context({ scene_hashes = { 3948693853 },"
                   " game_mode = { current_phase = 20, is_playable = true } })")
        pre, post = rt.eval("fire(1, obj('app.PropFilamentContainerObject', 16.5, 0.25, 43.75))")
        self.assertEqual((pre, post), ("CALL_ORIGINAL", "RET"))
        rt.eval("fire(1, obj('app.SomeOtherContainerObject', 1, 2, 3))")   # not allowlisted
        rt.eval("fire(2, obj('app.TreasureBoxPropDriver', 5.5, 6.5, 7.5))")
        b = self.block(rt)
        self.assertEqual(list(b), BLOCK_KEYS)
        self.assertTrue(b["known"])
        self.assertFalse(b["truncated"])
        self.assertEqual(b["next_aseq"], 2)
        self.assertEqual(len(b["events"]), 2)
        e0, e1 = b["events"]
        self.assertEqual(list(e0), EVENT_KEYS)
        self.assertEqual(e0["aseq"], 0)
        self.assertEqual(e0["kind"], "container_acquire")
        self.assertEqual(e0["method"], "app.DropItemContainerObject.acquireItems")
        self.assertEqual(e0["position"], [16.5, 0.25, 43.75])
        self.assertEqual(e0["position_source"], "pre_call_gameobject_transform")
        self.assertEqual((e0["phase"], e0["is_playable"]), (20, True))
        self.assertEqual(e0["scene_hashes"], [3948693853])
        self.assertEqual(e0["object_type"], "app.PropFilamentContainerObject")
        self.assertIsNone(e0["items"])
        self.assertIsNone(e0["spawn_id"])          # no PropSpawnParam on the mock GameObject
        self.assertIsInstance(e0["game_timestamp"], int)
        self.assertEqual((e1["aseq"], e1["kind"]), (1, "treasure_drop"))
        self.assertEqual(e1["method"], "app.TreasureBoxPropDriver.onItemDropEvent")

    def test_spawn_id_best_effort_read(self):
        rt = self.armed()
        self.assertTrue(rt.eval("AO.status().spawn_id_ready"))
        rt.execute("B = { %s }" % ", ".join(str(b) for b in SPAWN_BYTES))
        cases = [  # (lua expression for the fired object, expected spawn_id)
            ("with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), spawn_param(B))", SPAWN_ID),
            ("with_spawn(obj('app.TreasureBoxPropDriver', 1, 2, 3), spawn_param(B), 2)", SPAWN_ID),
            ("with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), spawn_param(B), 3)", None),
            ("with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), spawn_param({0,0,0,0,0,0,0,0,"
             "0,0,0,0,0,0,0,0}))", None),                                    # zero guid
            ("with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), spawn_param(nil))", None),
            ("with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), spawn_param(B, 'app.Other'))", None),
            ("with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), 'RAISE')", None),
        ]
        for expr, _ in cases:
            rt.execute("T = T + 1.0")
            rt.eval("fire(%d, %s)" % (2 if "TreasureBox" in expr else 1, expr))
        b = self.block(rt)
        self.assertEqual([e["spawn_id"] for e in b["events"]], [want for _, want in cases])
        # zero guid, nil _ID, wrong type and the raising read count; "not found" (depth 3) does not.
        self.assertEqual((b["spawn_id_ready"], b["spawn_read_errors"]), (True, 4))
        self.assertEqual(rt.eval("AO.status().spawn_read_errors"), 4)
        reasons = b["spawn_read_reasons"]
        self.assertEqual({k: v for k, v in reasons.items() if not k.startswith("error:")},
                         {"no_spawn_param_depth_limit": 1, "id_zero": 1, "id_nil": 1,
                          "type_mismatch:app.Other": 1})
        self.assertEqual(sum(1 for k in reasons if k.startswith("error:")), 1)
        st = rt.eval("AO.status()")
        self.assertEqual((st.state, st.faulted, b["known"]), ("armed", False, True))  # never faults

    def test_spawn_id_reasons_and_formats(self):
        rt = self.armed()
        rt.execute("B = { %s }" % ", ".join(str(b) for b in SPAWN_BYTES))
        for expr in ("with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), spawn_param(B))",   # on object
                     "with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), spawn_param(B), 1)",  # on parent
                     "with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), spawn_param(B), 2)",
                     "obj('app.PropFilamentContainerObject', 1, 2, 3)"):                               # none
            rt.execute("T = T + 1.0")
            rt.eval("fire(1, %s)" % expr)
        # a string-typed _ID (upper case) is normalised to the catalog format
        rt.execute("T = T + 1.0")
        rt.eval("fire(1, with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), "
                "Mock.typed_object({ _ID = '" + SPAWN_ID.upper() + "' }, 'app.PropSpawnParam')))")
        b = self.block(rt)
        ids = [e["spawn_id"] for e in b["events"]]
        self.assertEqual(ids, [SPAWN_ID] * 3 + [None, SPAWN_ID])
        for i in ids[:3]:   # identical to tools/build_catalog spawn ids: lowercase 8-4-4-4-12
            self.assertRegex(i, r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
        self.assertEqual(b["spawn_read_reasons"], {"no_spawn_param_no_parent": 1})
        self.assertEqual(b["spawn_read_errors"], 0)
        from bridge.acquisition_events import parse_acquisitions
        parsed = parse_acquisitions(b)
        self.assertEqual(dict(parsed.spawn_read_reasons), {"no_spawn_param_no_parent": 1})

    def test_spawn_read_unavailable_still_arms(self):
        rt = self.armed(typeof=False)
        self.assertFalse(rt.eval("AO.status().spawn_id_ready"))
        rt.execute("B = { %s }" % ", ".join(str(b) for b in SPAWN_BYTES))
        rt.eval("fire(1, with_spawn(obj('app.DropItemContainerObject', 1, 2, 3), spawn_param(B)))")
        b = self.block(rt)
        self.assertIsNone(b["events"][0]["spawn_id"])
        self.assertEqual((b["spawn_id_ready"], b["spawn_read_errors"]), (False, 0))

    def test_rate_limit_and_ring_cap(self):
        rt = self.armed()
        for _ in range(9):   # 9 fires inside one second -> 8 recorded
            rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        b = self.block(rt)
        self.assertEqual((b["next_aseq"], len(b["events"]), b["truncated"]), (8, 8, True))
        rt.execute("T = T + 1.0")
        for _ in range(70):   # 5/s, under the cap -> all recorded, ring keeps 64
            rt.execute("T = T + 0.2")
            rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        b = self.block(rt)
        self.assertEqual(b["next_aseq"], 78)
        self.assertEqual([e["aseq"] for e in b["events"]], list(range(14, 78)))

    def test_hook_fault_disables_module_not_game(self):
        rt = self.armed()
        rt.execute("bad = obj('app.DropItemContainerObject', 1, 2, 3);"
                   "function bad:get_type_definition() error('boom') end")
        self.assertEqual(rt.eval("fire(1, bad)"), ("CALL_ORIGINAL", "RET"))
        self.assertEqual(rt.eval("AO.status().state"), "faulted")
        rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        b = self.block(rt)
        self.assertEqual((b["known"], b["next_aseq"], b["events"]), (False, 0, []))

    def test_lua_blocks_parse_with_python_bridge_parser(self):
        """Cross-contract guard: every producer state must pass bridge.acquisition_events."""
        import sys
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from bridge.acquisition_events import parse_acquisitions

        states = {}
        rt = self.rt()
        states["disabled"] = self.block(rt)
        rt = self.armed()
        states["armed_empty"] = self.block(rt)
        rt.execute("AO.sample_context({ scene_hashes = { 3948693853 },"
                   " game_mode = { current_phase = 20, is_playable = true } })")
        rt.eval("fire(1, obj('app.PropFilamentContainerObject', 16.5, 0.25, 43.75))")
        states["one_event"] = self.block(rt)
        for _ in range(9):   # rate-limited burst -> truncated
            rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        states["rate_limited"] = self.block(rt)
        rt.execute("T = T + 1.0")
        for _ in range(70):   # ring eviction past 64
            rt.execute("T = T + 0.2")
            rt.eval("fire(2, obj('app.TreasureBoxPropDriver', 5.5, 6.5, 7.5))")
        states["ring_evicted"] = self.block(rt)
        rt = self.armed()   # game_mode not provided -> phase/is_playable null
        rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        states["no_game_mode"] = self.block(rt)
        rt = self.armed()   # duplicate scene hashes are de-duplicated by the producer
        rt.execute("AO.sample_context({ scene_hashes = { 7, 7, 9 },"
                   " game_mode = { current_phase = 20, is_playable = true } })")
        rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        states["dup_hashes"] = self.block(rt)
        self.assertEqual(states["dup_hashes"]["events"][0]["scene_hashes"], [7, 9])
        rt = self.armed()   # out-of-range coordinate -> unrecorded, does not poison the ring
        rt.eval("fire(1, obj('app.DropItemContainerObject', 2000000, 0, 0))")
        rt.eval("fire(1, obj('app.DropItemContainerObject', 1, 2, 3))")
        states["coord_out_of_range"] = self.block(rt)
        self.assertTrue(states["coord_out_of_range"]["truncated"])
        self.assertEqual(len(states["coord_out_of_range"]["events"]), 1)
        rt = self.armed()   # /2: spawn_id string (own GameObject, ancestor) and null
        rt.execute("B = { %s }" % ", ".join(str(b) for b in SPAWN_BYTES))
        rt.eval("fire(1, with_spawn(obj('app.PropFilamentContainerObject', 1, 2, 3), spawn_param(B)))")
        rt.eval("fire(2, with_spawn(obj('app.TreasureBoxPropDriver', 4, 5, 6), spawn_param(B), 1))")
        rt.eval("fire(1, obj('app.DropFilamentContainerObject', 7, 8, 9))")
        rt.eval("fire(1, with_spawn(obj('app.DropItemContainerObject', 1, 2, 4), 'RAISE'))")
        states["spawn_ids"] = self.block(rt)
        self.assertEqual(states["spawn_ids"]["spawn_read_errors"], 1)
        self.assertEqual([e["spawn_id"] for e in states["spawn_ids"]["events"]],
                         [SPAWN_ID, SPAWN_ID, None, None])

        for name, raw in states.items():
            with self.subTest(state=name):
                self.assertEqual(raw["schema"], SCHEMA)
                parsed = parse_acquisitions(raw)
                self.assertEqual(parsed.next_aseq, raw["next_aseq"])
                self.assertEqual([e.aseq for e in parsed.events], [e["aseq"] for e in raw["events"]])
                self.assertEqual([e.spawn_id for e in parsed.events], [e["spawn_id"] for e in raw["events"]])
                self.assertEqual(list(raw), BLOCK_KEYS)
                self.assertEqual((parsed.spawn_id_ready, parsed.spawn_read_errors),
                                 (raw["spawn_id_ready"], raw["spawn_read_errors"]))
                for e in raw["events"]:
                    self.assertEqual(list(e), EVENT_KEYS)
        self.assertEqual(states["one_event"]["events"][0]["aseq"], 0)
        # The /1 shape (no spawn_id / spawn block keys) still parses; a /2 block missing
        # them, or a /1 block carrying them, does not.
        v1 = json.loads(json.dumps(states["spawn_ids"]))
        for e in v1["events"]:
            del e["spawn_id"]
        with self.assertRaises(ValueError):
            parse_acquisitions(v1)
        v1["schema"] = "pragmata.acquisitions/1"
        with self.assertRaises(ValueError):
            parse_acquisitions(v1)
        del v1["spawn_id_ready"], v1["spawn_read_errors"], v1["spawn_read_reasons"]
        p1 = parse_acquisitions(v1)
        self.assertEqual([e.spawn_id for e in p1.events], [None] * 4)
        self.assertEqual((p1.spawn_id_ready, p1.spawn_read_errors), (None, None))
        v2 = json.loads(json.dumps(states["spawn_ids"]))
        del v2["spawn_read_errors"]
        with self.assertRaises(ValueError):
            parse_acquisitions(v2)

    def test_build_pin_mismatch_installs_nothing(self):
        rt = self.rt(pin="0x140000000")
        rt.execute("AO.set_enabled(true); st = AO.try_install({ sdk = sdk })")
        self.assertEqual(rt.eval("st.state"), "failed")
        self.assertEqual(rt.eval("st.blocker"), "build_pin_mismatch")
        self.assertEqual(rt.eval("H.hook_calls"), 0)


if __name__ == "__main__":
    unittest.main()
