"""Opt-in discovery `enhance_levels` section (observer.lua + enhance_levels_observer.lua) and
its Lua -> Python contract (bridge.enhance_levels). Mocked-SDK only (Lupa): a green run is NOT
evidence that the live app.EnhanceManager / Dictionary layout holds.

    .venv/Scripts/python.exe -I tests/test_enhance_levels.py
"""
from __future__ import annotations

import copy
import json
import pathlib
import re
import sys
import unittest

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from bridge.enhance_levels import (  # noqa: E402
    LOG, PARK, EnhanceLevelsError, diff_enhance_levels, parse_enhance_levels,
)
from bridge.ipc import validate_observer_blob  # noqa: E402
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE  # noqa: E402

LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"


def _blk(perks, *, seq, known=True, err=None):
    return {"schema": "pragmata.enhance_levels/1", "known": known, "version": 4 if known else None,
            "read_sequence": seq, "reads": 1, "error_count": 0 if known else 1, "last_error": err,
            "perks_total": len(perks) if known else None,
            "perks": [{"perk_id": p, "level": l, "unlocked": True} for p, l in perks] if known else []}


def _snap(block, seq, *, boot="b1"):
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": {"known": True, "resources": []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": [], "game_mode": copy.deepcopy(IN_GAMEPLAY_MODE), "enhance_levels": block}
    return validate_observer_blob(blob)


class Parser(unittest.TestCase):
    def test_valid_unknown_and_bad(self):
        b = parse_enhance_levels(_blk([(1, 0), (7, 3)], seq=3))
        self.assertEqual([(p.perk_id, p.level, p.unlocked) for p in b.perks], [(1, 0, True), (7, 3, True)])
        u = parse_enhance_levels(_blk([], seq=3, known=False, err="boom"))
        self.assertEqual((u.known, u.last_error), (False, "boom"))
        for mutate in (lambda d: d["perks"].reverse(), lambda d: d.update(perks_total=1),
                       lambda d: d.update(extra=1), lambda d: d.pop("last_error"),
                       lambda d: d.update(last_error="x" * 257), lambda d: d.update(version=None),
                       lambda d: d["perks"][0].update(unlocked=1),
                       lambda d: d["perks"][0].update(perk_id=2**32),
                       lambda d: d["perks"][1].update(perk_id=1), lambda d: d.update(read_sequence=0)):
            d = _blk([(1, 0), (7, 3)], seq=3)
            mutate(d)
            with self.assertRaises(EnhanceLevelsError):
                parse_enhance_levels(d)
        d = _blk([], seq=3, known=False)
        d["perks"] = [{"perk_id": 1, "level": 0, "unlocked": True}]
        with self.assertRaises(EnhanceLevelsError):
            parse_enhance_levels(d)


class Differ(unittest.TestCase):
    def test_increase_and_parks(self):
        a, b = _snap(_blk([(1, 0), (7, 2)], seq=1), 1), _snap(_blk([(1, 0), (7, 3)], seq=2), 2)
        step = diff_enhance_levels(a, b)
        self.assertEqual((step.action, [(c.perk_id, c.old, c.new) for c in step.increases]),
                         (LOG, [(7, 2, 3)]))
        down = _snap(_blk([(1, 0), (7, 1)], seq=3), 3)
        self.assertEqual(diff_enhance_levels(b, down).reason, "state_discontinuity")
        new = _snap(_blk([(1, 0), (7, 3), (9, 0)], seq=4), 4)
        self.assertEqual(diff_enhance_levels(b, new).reason, "state_discontinuity")
        title = _snap(_blk([(1, 0), (7, 3)], seq=5), 5, boot="b2")
        self.assertEqual(diff_enhance_levels(a, title).action, PARK)
        self.assertEqual(diff_enhance_levels(None, a).action, PARK)


FIXTURE = r"""
function el_install(cfg)
  EL = { touch = 0, perks = cfg.perks, version = 1 }
  local types = registry.types
  local function td(n)
    local t = types[n]
    if t == nil then t = { get_full_name = function() return n end }; types[n] = t end
    return t
  end
  local function obj(n, v) v = v or {}; v.get_type_definition = function() return td(n) end; return v end
  local function fld(owner, n, t)
    return { get_name = function() return n end, get_type = function() return td(t) end,
      get_declaring_type = function() return td(owner) end,
      is_static = function() return false end, is_literal = function() return false end,
      get_data = function(self, o) return o[n] end }
  end
  local function spec(owner, fs)
    td(owner).get_field = function(self, n) if fs[n] then return fld(owner, n, fs[n]) end end
  end
  local M, P, U = 'app.EnhanceManager', 'app.EquipmentPerk', 'app.PossessionPerkUnit'
  local D = 'System.Collections.Generic.Dictionary`2<System.UInt32,app.PossessionPerkUnit>'
  local E = cfg.entry_t or 'System.Collections.Generic.Dictionary`2.Entry<System.UInt32,app.PossessionPerkUnit>'
  spec(M, { _EquipmentPerkMainGame = P })
  spec(P, { _PossessionPerkDict = D })
  spec(U, { _ID = 'System.UInt32', _Level = 'System.Int32', _Unlock = 'System.Boolean' })
  spec(D, { _count = 'System.Int32', _version = 'System.Int32', _entries = E .. '[]' })
  spec(E, { key = 'System.UInt32', value = U, next = 'System.Int32',
    hashCode = cfg.old_layout and 'System.Int32' or 'System.UInt32' })
  EL.build = function()
    local els = {}
    for i, p in ipairs(EL.perks) do
      local hc, nx = 100 + i, -1
      if p.free then
        if cfg.old_layout then hc = -1 else hc, nx = 4000000000, -3 end  -- core: StartOfFreeList - next
      end
      els[i] = obj(E, { hashCode = hc, next = nx, key = p.id, value = obj(U, { _ID = p.id, _Level = p.level, _Unlock = p.unlock ~= false }) })
      if p.free then els[i].value = nil; els[i].key = 0 end
    end
    local arr = obj(E .. '[]'); arr.get_size = function() return #els + (cfg.spare or 0) end
    arr.get_element = function(self, i) return els[i + 1] end
    EL.arr = arr
    registry.singletons[M] = obj(M, { _EquipmentPerkMainGame = obj(P, { _PossessionPerkDict =
      obj(D, { _count = cfg.count or #els, _version = EL.version, _entries = arr }) }) })
  end
  EL.build()
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  sdk.find_type_definition = function(n) if n == M then EL.touch = EL.touch + 1 end return fdt(n) end
  sdk.get_managed_singleton = function(n) if n == M then EL.touch = EL.touch + 1 end return gms(n) end
end
T = 0
os.clock = function() return T end
function el_poll(times)
  for _ = 1, times do snap = O.build_snapshot(); T = T + 0.5 end
  return snap
end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, perks="{ {id=9, level=2}, {id=3, level=0}, {id=5, level=1, unlock=false} }", extra=""):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        rt.execute(f"el_install({{ perks = {perks}{extra} }})")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def poll(self, rt, n):
        rt.execute(f"S = el_poll({n})")
        return json.loads(rt.eval("E._json_encode(S)"))

    def test_off_by_default_no_key_no_reads(self):
        src = (LUA_SRC / "pragmata_ap.lua").read_text(encoding="utf-8")
        self.assertRegex(re.sub(r"--[^\n]*", "", src), r"local ENHANCE_LEVELS_ENABLED = false")
        rt = self.rt()
        doc = self.poll(rt, 3)
        self.assertNotIn("enhance_levels", doc)
        self.assertEqual(rt.eval("EL.touch"), 0)

    def test_enabled_sorted_throttled_and_increase(self):
        rt = self.rt()
        rt.execute("O.set_enhance_levels_enabled(true)")
        d1 = self.poll(rt, 1)
        self.assertEqual(list(d1["enhance_levels"]), ["schema", "known", "version", "read_sequence", "reads",
                                                      "error_count", "last_error", "resolved_names", "perks_total", "perks"])
        self.assertIn("entry=", d1["enhance_levels"]["resolved_names"])
        p = parse_enhance_levels(d1["enhance_levels"])
        self.assertEqual([(x.perk_id, x.level, x.unlocked) for x in p.perks],
                         [(3, 0, True), (5, 1, False), (9, 2, True)])
        self.assertEqual((p.known, p.version, p.read_sequence), (True, 1, d1["sequence"]))
        rt.execute("EL.perks[1].level = 3; EL.build()")
        d2 = self.poll(rt, 1)       # T=0.5 throttled
        self.assertNotEqual(d2["enhance_levels"]["read_sequence"], d2["sequence"])
        d3 = self.poll(rt, 1)       # T=1.0 re-read
        self.assertEqual(d3["enhance_levels"]["read_sequence"], d3["sequence"])

        def wm(d):
            d = copy.deepcopy(d); d["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
            return validate_observer_blob(d)
        step = diff_enhance_levels(wm(d1), wm(d3))
        self.assertEqual((step.action, [(c.perk_id, c.old, c.new) for c in step.increases]),
                         (LOG, [(9, 2, 3)]))

    def test_free_slots_skipped(self):
        rt = self.rt(perks="{ {id=4, level=1}, {free=true}, {id=2, level=0} }")
        rt.execute("O.set_enhance_levels_enabled(true)")
        p = parse_enhance_levels(self.poll(rt, 1)["enhance_levels"])
        self.assertEqual([x.perk_id for x in p.perks], [2, 4])

    def test_free_slots_skipped_old_layout(self):
        rt = self.rt(perks="{ {id=4, level=1}, {free=true}, {id=2, level=0} }", extra=", old_layout = true")
        rt.execute("O.set_enhance_levels_enabled(true)")
        p = parse_enhance_levels(self.poll(rt, 1)["enhance_levels"])
        self.assertEqual([x.perk_id for x in p.perks], [2, 4])

    def test_bad_entry_type_is_unknown_with_last_error(self):
        rt = self.rt(extra=", entry_t = 'Something.Else'")
        rt.execute("O.set_enhance_levels_enabled(true)")
        doc = self.poll(rt, 1)
        p = parse_enhance_levels(doc["enhance_levels"])
        self.assertEqual((p.known, p.error_count), (False, 1))
        self.assertIn("unexpected _entries type", p.last_error)
        self.assertEqual(doc["errors"].get("enhance_levels_unavailable"), 1)

    def test_qualified_entry_array_name_resolves_via_candidates(self):
        q = ("System.Collections.Generic.Dictionary`2.Entry[[System.UInt32, System.Private.CoreLib, "
             "Version=1.0.0.0, Culture=neutral, PublicKeyToken=null],[app.PossessionPerkUnit, "
             "System.Private.CoreLib, Version=1.0.0.0, Culture=neutral, PublicKeyToken=null]]")
        rt = self.rt(extra=f", entry_t = '{q}', entry_find = 'Entry<System.UInt32,app.PossessionPerkUnit>'")
        rt.execute("O.set_enhance_levels_enabled(true)")
        p = self.poll(rt, 1)["enhance_levels"]
        self.assertTrue(p["known"], p["last_error"])
        self.assertIn("entry=", p["resolved_names"])

    def test_missing_type_error_names_what_failed(self):
        rt = self.rt()
        rt.execute("O.set_enhance_levels_enabled(true); registry.types['app.PossessionPerkUnit'] = nil;"
                   " local f = sdk.find_type_definition;"
                   " sdk.find_type_definition = function(n) if n == 'app.PossessionPerkUnit' then return nil end return f(n) end")
        p = self.poll(rt, 1)["enhance_levels"]
        self.assertFalse(p["known"])
        self.assertIn("missing type: unit", p["last_error"])

    def test_over_cap_and_capacity_refused(self):
        rt = self.rt(extra=", count = 600")
        rt.execute("O.set_enhance_levels_enabled(true)")
        self.assertFalse(self.poll(rt, 1)["enhance_levels"]["known"])
        rt = self.rt(extra=", count = 5")     # count above the entries array capacity
        rt.execute("O.set_enhance_levels_enabled(true)")
        p = parse_enhance_levels(self.poll(rt, 1)["enhance_levels"])
        self.assertIn("capacity mismatch", p.last_error)

    def test_changed_during_read_is_unknown(self):
        rt = self.rt()
        rt.execute("""O.set_enhance_levels_enabled(true)
            local d = registry.singletons['app.EnhanceManager']._EquipmentPerkMainGame._PossessionPerkDict
            local ge = EL.arr.get_element
            EL.arr.get_element = function(s, i) d._version = 99; return ge(s, i) end""")
        p = parse_enhance_levels(self.poll(rt, 1)["enhance_levels"])
        self.assertEqual(p.known, False)
        self.assertIn("changed during read", p.last_error)


if __name__ == "__main__":
    unittest.main()
