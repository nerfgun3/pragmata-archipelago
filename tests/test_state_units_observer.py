"""Static + mocked-SDK checks for the opt-in `state_units` observer section
(lua/autorun/pragmata_ap/state_units_observer.lua via observer.lua) and its Lua -> Python contract
(bridge.state_units).

Mocked SDK only (Lupa): covers module logic and the JSON shape, not the live StateManager layout.

Run:  python -I -m unittest discover -s tests -p test_state_units_observer.py
"""

import json
import pathlib
import re
import sys
import unittest

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover - environment gate
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
READER = LUA_SRC / "pragmata_ap" / "state_units_observer.lua"
WATCH = LUA_SRC / "pragmata_ap" / "state_units_watch.lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"
OBSERVER = LUA_SRC / "pragmata_ap" / "observer.lua"
MAPPING = REPO / "data" / "state_units_watch.json"
SCHEMA = "pragmata.state_units/2"
STATS = "require('pragmata_ap.state_units_observer').stats()"

# In-gameplay game_mode stub so Lua snapshots can form a mode-qualified pair.
GM_STUB = r"""
GM = { status = "ok", manager_present = true, manager_type = "app.MainModeManager",
  is_in_gameplay = true, is_mode_transition_requested = false, in_game_mode_present = true,
  in_game_mode_type = "app.InGameMode", current_phase = 20,
  phase_type = "app.InGameMode.InGameModePhase", is_playable = true }
package.loaded["pragmata_ap.game_mode_observer"] = { build = function()
  local out = { __order = { "status", "manager_present", "manager_type", "is_in_gameplay",
    "is_mode_transition_requested", "in_game_mode_present", "in_game_mode_type",
    "current_phase", "phase_type", "is_playable" } }
  for k, v in pairs(GM) do out[k] = v end
  return out
end }
"""

FIXTURE = r"""
function su_install(cfg)
  cfg = cfg or {}
  SU = { elements = 0, values = 0, touch = 0 }
  local types = registry.types
  local function td(n)
    local t = types[n]
    if t == nil then t = { get_full_name = function() return n end }; types[n] = t end
    return t
  end
  local function obj(n, v) v = v or {}; v.get_type_definition = function() return td(n) end; return v end
  local manager = 'app.StateManager'; local save = manager .. '.SaveData'; local unit = manager .. '.Unit'
  local list = 'System.Collections.Generic.List`1<app.StateManager.Unit>'; local array = unit .. '[]'
  local specs = { [manager] = { ['<savedata>k__BackingField'] = save }, [save] = { Units = list },
    [unit] = { Hash = 'System.UInt32', StateBits = 'System.UInt32', InitialStateBits = 'System.UInt32' },
    [list] = { _size = 'System.Int32', _version = 'System.Int32', _items = array } }
  local function fld(owner, n, t)
    return { get_name = function() return n end, get_type = function() return td(t) end,
      get_declaring_type = function() return td(owner) end,
      is_static = function() return false end, is_literal = function() return false end,
      get_data = function(self, o) SU.values = SU.values + 1; return o[n] end }
  end
  for owner, fs in pairs(specs) do
    td(owner).get_field = function(self, n) if not fs[n] then return nil end return fld(owner, n, fs[n]) end
  end
  td(manager).get_fields = function() return { fld(manager, '<savedata>k__BackingField', save) } end
  td(array)
  SU.mkunit = function(h, b) return obj(unit, { Hash = h, StateBits = b, InitialStateBits = 0 }) end
  SU.rows = {}
  for i, r in ipairs(cfg.units or {}) do SU.rows[i] = SU.mkunit(r[1], r[2]) end
  SU.array = obj(array)
  SU.array.get_size = function() return cfg.capacity or #SU.rows end
  SU.array.get_element = function(self, i) SU.elements = SU.elements + 1; return SU.rows[i + 1] end
  SU.list = obj(list, { _size = cfg.size or #SU.rows, _version = cfg.version or 1, _items = SU.array })
  SU.save = obj(save, { Units = SU.list })
  SU.mgr = obj(manager, { ['<savedata>k__BackingField'] = SU.save })
  if not cfg.no_manager then registry.singletons[manager] = SU.mgr end
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  local function touched(n) if type(n) == 'string' and n:find('StateManager', 1, true) then SU.touch = SU.touch + 1 end end
  sdk.find_type_definition = function(n) touched(n); return fdt(n) end
  sdk.get_managed_singleton = function(n) touched(n); return gms(n) end
  SU.set_bits = function(h, b) for _, u in ipairs(SU.rows) do if u.Hash == h then u.StateBits = b end end end
end
T = 0
os.clock = function() return T end
"""


def _code(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


class StaticChecks(unittest.TestCase):
    def test_default_off_flags(self):
        entry, obs = _code(ENTRY), _code(OBSERVER)
        self.assertRegex(entry, r"local STATE_UNITS_ENABLED\s*=\s*false")
        self.assertIn("observer.set_state_units_enabled(STATE_UNITS_ENABLED)", entry)
        self.assertRegex(obs, r"local _state_units_enabled\s*=\s*false")
        for path in (ENTRY, OBSERVER, READER):
            self.assertNotRegex(_code(path), r"set_state_units_enabled\(\s*true")

    def test_reader_is_field_only(self):
        mod = _code(READER)
        allowed = {"get_full_name", "get_type_definition", "get_field", "get_fields", "get_name",
                    "get_declaring_type", "get_type", "is_static", "is_literal", "get_data",
                    "get_size", "get_element"}
        self.assertEqual(set(re.findall(r":(\w+)\(", mod)) - allowed, set())
        self.assertEqual(set(re.findall(r"sdk\.(\w+)", mod)), {"find_type_definition", "get_managed_singleton"})
        for bad in (r"set_field", r"(?<!p)call\(", r"hook", r"\bio\.", r"\bos\.",
                    r"create_instance", r"write"):
            self.assertIsNone(re.search(bad, mod), bad)
        self.assertRegex(mod, r"local CAP\s*=\s*4096\b")
        self.assertRegex(mod, r"local MAX_WATCH\s*=\s*512\b")

    def test_watch_file_matches_generated_mapping(self):
        text = WATCH.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("-- Generated by the state-units watch-list build"))
        hashes = [int(x) for x in re.findall(r"^\s+(\d+), -- \w+$", text, flags=re.M)]
        mapping = json.loads(MAPPING.read_text(encoding="utf-8"))
        self.assertEqual(hashes, [u["hash"] for u in mapping["units"]])
        self.assertEqual(hashes, sorted(set(hashes)))
        self.assertLessEqual(len(hashes), 512)


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, gm_stub=False, **cfg):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        if gm_stub:
            rt.execute(GM_STUB)
        units = ", ".join("{%d, %d}" % u for u in cfg.pop("units", [(10, 0x80), (20, 0), (30, 1)]))
        opts = ", ".join(f"{k} = {str(v).lower()}" for k, v in cfg.items())
        rt.execute(f"su_install({{ units = {{ {units} }}{', ' if opts else ''}{opts} }})")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def enable(self, rt, watch="{30, 10, 20, 99}"):
        ok = rt.eval(f"(function() local ok, n = O.set_state_units_watch({watch}); return ok end)()")
        rt.execute("O.set_state_units_enabled(true)")
        return ok

    def snap(self, rt):
        rt.execute("snap = O.build_snapshot()")
        return json.loads(rt.eval("E._json_encode(snap)"))

    def test_disabled_omits_key_and_touches_nothing(self):
        rt = self.rt()
        self.assertFalse(rt.eval("O.state_units_enabled()"))
        self.assertEqual(rt.eval("O.state_units_watch_count()"),
                         len(json.loads(MAPPING.read_text(encoding="utf-8"))["units"]))
        doc = self.snap(rt)
        self.assertNotIn("state_units", doc)
        self.assertEqual(rt.eval("SU.touch"), 0)
        self.assertEqual(doc["schema"], 1)

    def test_enabled_schema_sorted_and_tristate(self):
        rt = self.rt()
        self.assertTrue(self.enable(rt))
        doc = self.snap(rt)
        block = doc["state_units"]
        self.assertEqual(list(block), ["schema", "known", "version", "read_sequence", "units"])
        self.assertEqual((block["schema"], block["known"], block["version"]), (SCHEMA, True, 1))
        self.assertEqual(block["read_sequence"], doc["sequence"])
        self.assertEqual(block["units"], [{"hash": 10, "bits": 128}, {"hash": 20, "bits": 0},
                                          {"hash": 30, "bits": 1}, {"hash": 99, "bits": None}])
        self.assertEqual([list(u) for u in block["units"]], [["hash", "bits"]] * 4)

    def test_reads_every_poll_with_read_sequence(self):
        rt = self.rt()
        self.enable(rt)
        first = self.snap(rt)
        rt.execute("SU.set_bits(20, 128); T = 0.5")   # next 2 Hz poll sees the change
        second = self.snap(rt)
        self.assertEqual(second["state_units"]["units"][1], {"hash": 20, "bits": 128})
        self.assertEqual(rt.eval(STATS + ".reads"), 2)
        rt.execute("T = 0.5")                          # even with no clock advance
        third = self.snap(rt)
        self.assertEqual(rt.eval(STATS + ".reads"), 3)
        for doc in (first, second, third):
            self.assertEqual(doc["state_units"]["read_sequence"], doc["sequence"])
        self.assertEqual([d["sequence"] for d in (first, second, third)],
                         [first["sequence"], first["sequence"] + 1, first["sequence"] + 2])

    def test_absent_watched_hash_rescans_bounded(self):
        rt = self.rt(units=[(10, 0x80), (20, 0), (30, 1), (40, 0)])
        self.enable(rt)                                # watch has 99, absent at scan time
        self.snap(rt)
        self.assertEqual(rt.eval(STATS + ".full_scans"), 1)
        # 99 appears in place: same _version and _size.
        rt.execute("SU.rows[4] = SU.mkunit(99, 128)")
        for t in (0.5, 5, 9.5):
            rt.execute(f"T = {t}")
            self.assertIsNone(self.snap(rt)["state_units"]["units"][3]["bits"])
        self.assertEqual(rt.eval(STATS + ".full_scans"), 1)
        rt.execute("T = 10")
        self.assertEqual(self.snap(rt)["state_units"]["units"][3], {"hash": 99, "bits": 128})
        self.assertEqual(rt.eval(STATS + ".full_scans"), 2)
        rt.execute("T = 40")                          # nothing absent now: no further rescans
        self.snap(rt)
        self.assertEqual(rt.eval(STATS + ".full_scans"), 2)
        # Permanently absent hash: at most one rescan per 10 s, plus on a backwards clock.
        rt = self.rt()
        self.enable(rt)
        for k in range(41):                            # 0 .. 20 s at 2 Hz
            rt.execute(f"T = {k * 0.5}")
            self.snap(rt)
        self.assertEqual(rt.eval(STATS + ".full_scans"), 3)   # t = 0, 10, 20
        rt.execute("T = 1")
        self.snap(rt)
        self.assertEqual(rt.eval(STATS + ".full_scans"), 4)

    def test_full_scan_only_on_version_change_and_hash_recheck(self):
        rt = self.rt()
        self.enable(rt)
        stats = STATS + ".full_scans"
        self.snap(rt)
        self.assertEqual(rt.eval(stats), 1)
        rt.execute("SU.elements = 0; T = 2")
        self.snap(rt)
        self.assertEqual((rt.eval(stats), rt.eval("SU.elements")), (1, 3))  # cached indices only
        rt.execute("SU.list._version = 2; T = 4")
        self.snap(rt)
        self.assertEqual(rt.eval(stats), 2)
        # Same version, units moved: the Hash re-check forces one rescan, bits stay right.
        rt.execute("SU.rows[1], SU.rows[3] = SU.rows[3], SU.rows[1]; SU.set_bits(30, 33); T = 6")
        block = self.snap(rt)["state_units"]
        self.assertEqual(rt.eval(stats), 3)
        self.assertEqual([u["bits"] for u in block["units"]], [128, 0, 33, None])

    def test_unknown_when_manager_missing(self):
        rt = self.rt(no_manager=True)
        self.enable(rt)
        doc = self.snap(rt)
        block = doc["state_units"]
        self.assertEqual((block["known"], block["version"]), (False, None))
        self.assertEqual([u["bits"] for u in block["units"]], [None] * 4)
        self.assertEqual(doc["errors"].get("state_units_unavailable"), 1)

    def test_caps(self):
        rt = self.rt()
        self.assertFalse(self.enable(rt, "(function() local t = {} for i = 1, 513 do t[i] = i end return t end)()"))
        self.assertEqual(rt.eval("O.state_units_watch_count()"), 0)
        self.assertEqual(self.snap(rt)["state_units"]["units"], [])
        for bad in ("{1, 1}", "{-1}", "{1.5}", "{4294967296}", "{1, x = 2}", "'1'", "{true}"):
            with self.subTest(watch=bad):
                self.assertFalse(self.enable(rt, bad))
        rt = self.rt(size=4097, capacity=4097)
        self.enable(rt)
        rt.execute("SU.elements = 0")
        block = self.snap(rt)["state_units"]
        self.assertFalse(block["known"])
        self.assertEqual(rt.eval("SU.elements"), 0)

    def test_lua_blocks_parse_with_python_bridge_parser(self):
        """Cross-contract guard: every producer state must pass bridge.state_units."""
        from bridge.ipc import validate_observer_blob
        from bridge.state_units import StateUnitsError, block_from_snapshot, parse_state_units

        states = {}
        rt = self.rt()
        self.enable(rt)
        states["known"] = self.snap(rt)
        rt.execute("SU.list._version = 7; SU.set_bits(20, 129); T = 2")
        states["version_bump"] = self.snap(rt)
        self.enable(rt, "{}")
        states["empty_watch"] = self.snap(rt)
        rt = self.rt(no_manager=True)
        self.enable(rt)
        states["unknown"] = self.snap(rt)
        rt = self.rt(size=4097, capacity=4097)
        self.enable(rt)
        states["oversize"] = self.snap(rt)
        rt = self.rt(units=[(5, 1), (5, 2)])
        self.enable(rt, "{5}")
        states["duplicate_hash"] = self.snap(rt)
        rt = self.rt()
        self.enable(rt)
        rt.execute("require('pragmata_ap.state_units_observer').read = function() error('boom') end")
        states["reader_raises"] = self.snap(rt)
        for name, doc in states.items():
            with self.subTest(state=name):
                raw = doc["state_units"]
                parsed = parse_state_units(raw)
                self.assertEqual(parsed.known, raw["known"])
                self.assertEqual(parsed.read_sequence, doc["sequence"])
                self.assertEqual([(u.hash, u.bits) for u in parsed.units],
                                 [(u["hash"], u["bits"]) for u in raw["units"]])
                self.assertEqual(block_from_snapshot(validate_observer_blob(doc)), parsed)
        self.assertEqual(states["version_bump"]["state_units"]["version"], 7)
        self.assertFalse(states["duplicate_hash"]["state_units"]["known"])
        self.assertFalse(states["reader_raises"]["state_units"]["known"])
        self.assertEqual(states["reader_raises"]["errors"].get("state_units_read_failed"), 1)
        # A read without a valid sequence emits read_sequence null -> the parser rejects it.
        rt = self.rt()
        for arg in ("nil", "0", "1.5", "-3"):
            with self.subTest(read_sequence=arg):
                raw = json.loads(rt.eval(
                    f"E._json_encode(require('pragmata_ap.state_units_observer').read(sdk, {{10}}, {arg}, 0))"))
                self.assertIsNone(raw["read_sequence"])
                with self.assertRaises(StateUnitsError):
                    parse_state_units(raw)

    def test_lua_to_detector_cross_contract(self):
        """Lua /2 snapshots through the real IPC parser into decide_step."""
        from bridge.ipc import validate_observer_blob
        from bridge.state_unit_detector import SKIPPED_STALE_BLOCK, decide_step

        rt = self.rt(gm_stub=True)
        rt.execute("O.set_game_mode_enabled(true)")
        self.enable(rt, "{10, 20, 30}")
        masks, bindings = {10: 0x80, 20: 0x80, 30: 0x01}, {20: 990020}
        kw = dict(masks=masks, bindings=bindings, baseline=set(), accepted=set(), parked=set())
        d1 = self.snap(rt)
        rt.execute("SU.set_bits(20, 128); T = 0.5")
        d2 = self.snap(rt)
        step = decide_step(validate_observer_blob(d1), validate_observer_blob(d2), **kw)
        self.assertEqual([(d.hash, d.action, d.reason) for d in step.decisions],
                         [(20, "AUTO_SEND", "auto")])
        # Old-producer behaviour (block re-emitted in a later snapshot) fails closed.
        rt.execute("T = 1.0")
        d3 = self.snap(rt)
        d3["state_units"] = d1["state_units"]
        for prev, cur in ((d2, d3), (d3, self.snap(rt))):
            step = decide_step(validate_observer_blob(prev), validate_observer_blob(cur), **kw)
            self.assertEqual((step.skipped, step.decisions), (SKIPPED_STALE_BLOCK, ()))
        # A flip made while NOT playable is never AUTO-sent on the next qualified pair.
        rt.execute("GM.is_playable = false; GM.is_in_gameplay = false; SU.set_bits(10, 0); T = 2")
        e1 = self.snap(rt)
        rt.execute("SU.set_bits(10, 128)")
        e2 = self.snap(rt)                              # flip observed in a non-playable poll
        rt.execute("GM.is_playable = true; GM.is_in_gameplay = true; T = 2.5")
        e3 = self.snap(rt)
        e4 = self.snap(rt)
        bind10 = dict(kw, bindings={10: 990010})
        reasons = []
        for prev, cur in ((e1, e2), (e2, e3), (e3, e4)):
            step = decide_step(validate_observer_blob(prev), validate_observer_blob(cur), **bind10)
            self.assertEqual(step.auto_sends, ())
            reasons.append([d.reason for d in step.decisions])
        self.assertEqual(reasons, [["not_mode_qualified"], ["not_mode_qualified"],
                                   ["no_observed_transition"]])


if __name__ == "__main__":
    unittest.main()
