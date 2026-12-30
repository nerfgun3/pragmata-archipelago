"""Opt-in discovery `checkpoints` section (observer.lua + checkpoints_observer.lua) and its
Lua -> Python contract (bridge.checkpoints). Mocked-SDK only (Lupa): a green run is NOT
evidence that the live app.CheckPointManager layout holds.

    .venv/Scripts/python.exe -I tests/test_checkpoints.py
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
from bridge.checkpoints import (  # noqa: E402
    LOG, PARK, CheckpointsError, diff_checkpoints, parse_checkpoints,
)
from bridge.ipc import validate_observer_blob  # noqa: E402
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE  # noqa: E402

LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"


def _blk(ids, *, seq, known=True):
    return {"schema": "pragmata.checkpoints/1", "known": known, "version": 2 if known else None,
            "read_sequence": seq, "reads": 1, "error_count": 0 if known else 1,
            "released_total": len(ids) if known else None, "released": list(ids) if known else [],
            "last_access_id": None}


def _snap(block, seq, *, boot="b1"):
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": {"known": True, "resources": []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": [], "game_mode": copy.deepcopy(IN_GAMEPLAY_MODE), "checkpoints": block}
    return validate_observer_blob(blob)


class Parser(unittest.TestCase):
    def test_valid_unknown_and_bad(self):
        self.assertEqual(parse_checkpoints(_blk([1, 5, 9], seq=3)).released, (1, 5, 9))
        self.assertFalse(parse_checkpoints(_blk([], seq=3, known=False)).known)
        d = _blk([1], seq=3)
        d["last_error"] = "x" * 256
        self.assertEqual(parse_checkpoints(d).last_error, "x" * 256)
        for bad in ("x" * 257, 5):
            d["last_error"] = bad
            with self.assertRaises(CheckpointsError):
                parse_checkpoints(d)
        for mutate in (lambda d: d["released"].reverse(), lambda d: d.update(released_total=1),
                       lambda d: d.update(extra=1), lambda d: d["released"].append(2**32),
                       lambda d: d.update(read_sequence=0)):
            d = _blk([1, 5, 9], seq=3)
            mutate(d)
            with self.assertRaises(CheckpointsError):
                parse_checkpoints(d)


class Differ(unittest.TestCase):
    def test_new_release_and_parks(self):
        a, b = _snap(_blk([1, 5], seq=1), 1), _snap(_blk([1, 5, 9], seq=2), 2)
        step = diff_checkpoints(a, b)
        self.assertEqual((step.action, step.released), (LOG, (9,)))
        self.assertEqual(diff_checkpoints(None, a).skipped, "no_baseline")
        gone = _snap(_blk([1], seq=3), 3)
        self.assertEqual(diff_checkpoints(b, gone).reason, "state_discontinuity")
        title = _snap(_blk([1, 5, 9], seq=4), 4, boot="b2")
        self.assertEqual(diff_checkpoints(a, title).action, PARK)
        bulk = _snap(_blk([1, 5, 6, 7, 8, 9], seq=5), 5)
        self.assertEqual(diff_checkpoints(a, bulk).reason, "bulk_change")


FIXTURE = r"""
function cp_install(cfg)
  CP = { touch = 0, ids = cfg.ids, version = 1 }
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
  local M = 'app.CheckPointManager'
  local I = 'app.CheckPointInfo'
  local L = 'System.Collections.Generic.List`1<app.CheckPointInfo>'
  local A = I .. '[]'
  local mf = cfg.fields or { _ReleasedCheckPointList = cfg.decl or L, _Other = 'System.Int32' }
  td(M).get_field = function(self, n) if mf[n] then return fld(M, n, mf[n]) end end
  local lf = { _size = 'System.Int32', _version = 'System.Int32', _items = A }
  td(L).get_field = function(self, n) if lf[n] then return fld(L, n, lf[n]) end end
  td(I).get_field = function(self, n) if n == '_CheckPointHash' then return fld(I, n, 'System.UInt32') end end
  CP.build = function()
    local els = {}
    for i, h in ipairs(CP.ids) do els[i] = obj(I, { _CheckPointHash = h }) end
    local arr = obj(A); arr.get_size = function() return #els end
    arr.get_element = function(self, i) return els[i + 1] end
    registry.singletons[M] = obj(M, { _ReleasedCheckPointList = obj(L, { _size = #els, _version = CP.version, _items = arr }) })
  end
  CP.build()
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  sdk.find_type_definition = function(n) if n == M then CP.touch = CP.touch + 1 end return fdt(n) end
  sdk.get_managed_singleton = function(n) if n == M then CP.touch = CP.touch + 1 end return gms(n) end
end
T = 0
os.clock = function() return T end
function cp_poll(times)
  for _ = 1, times do snap = O.build_snapshot(); T = T + 0.5 end
  return snap
end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, ids="{ 9, 3, 5 }", extra=""):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        rt.execute(f"cp_install({{ ids = {ids}{extra} }})")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def poll(self, rt, n):
        rt.execute(f"S = cp_poll({n})")
        return json.loads(rt.eval("E._json_encode(S)"))

    def test_off_by_default_no_key_no_reads(self):
        src = (LUA_SRC / "pragmata_ap.lua").read_text(encoding="utf-8")
        self.assertRegex(re.sub(r"--[^\n]*", "", src), r"local CHECKPOINTS_ENABLED = false")
        rt = self.rt()
        doc = self.poll(rt, 2)
        self.assertNotIn("checkpoints", doc)
        self.assertEqual(rt.eval("CP.touch"), 0)

    def test_enabled_sorted_throttled_and_new_release(self):
        rt = self.rt()
        rt.execute("O.set_checkpoints_enabled(true)")
        d1 = self.poll(rt, 1)
        self.assertEqual(list(d1["checkpoints"]), ["schema", "known", "version", "read_sequence", "reads",
                                                   "error_count", "released_total", "released",
                                                   "last_access_id", "last_error"])
        p = parse_checkpoints(d1["checkpoints"])
        self.assertEqual((p.known, p.released, p.version, p.read_sequence),
                         (True, (3, 5, 9), 1, d1["sequence"]))
        rt.execute("CP.ids = { 9, 3, 5, 7 }; CP.build()")
        d2 = self.poll(rt, 1)       # T=0.5: throttled, old block re-emitted
        self.assertEqual(parse_checkpoints(d2["checkpoints"]).released, (3, 5, 9))
        self.assertNotEqual(d2["checkpoints"]["read_sequence"], d2["sequence"])
        d3 = self.poll(rt, 1)       # T=1.0: re-read
        self.assertEqual(d3["checkpoints"]["read_sequence"], d3["sequence"])

        def wm(d):
            d = copy.deepcopy(d); d["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
            return validate_observer_blob(d)
        step = diff_checkpoints(wm(d1), wm(d3))
        self.assertEqual((step.action, step.released), (LOG, (7,)))

    def test_no_candidate_field_is_unknown_and_counted(self):
        rt = self.rt(extra=", fields = { _Other = 'System.Int32' }")
        rt.execute("O.set_checkpoints_enabled(true)")
        doc = self.poll(rt, 1)
        p = parse_checkpoints(doc["checkpoints"])
        self.assertEqual((p.known, p.error_count), (False, 1))
        self.assertEqual(doc["errors"].get("checkpoints_unavailable"), 1)
        self.assertIn("field metadata mismatch", p.last_error)
        self.assertLessEqual(len(p.last_error), 256)

    def test_ilist_declared_type_and_duplicates_deduped(self):
        rt = self.rt(ids="{ 9, 3, 3, 5 }", extra=", decl = 'System.Collections.Generic.IList`1<app.CheckPointInfo>'")
        rt.execute("O.set_checkpoints_enabled(true)")
        p = parse_checkpoints(self.poll(rt, 1)["checkpoints"])
        self.assertEqual((p.known, p.released, p.last_error), (True, (3, 5, 9), None))

    def test_changed_during_read_is_unknown(self):
        rt = self.rt()
        rt.execute("""O.set_checkpoints_enabled(true)
            local a = registry.singletons['app.CheckPointManager']._ReleasedCheckPointList._items
            local ge = a.get_element
            a.get_element = function(s, i) registry.singletons['app.CheckPointManager']._ReleasedCheckPointList._version = 99; return ge(s, i) end""")
        p = parse_checkpoints(self.poll(rt, 1)["checkpoints"])
        self.assertEqual((p.known, p.error_count), (False, 1))
        self.assertIn("changed during read", p.last_error)

    def test_cap_refused(self):
        ids = "{" + ",".join(str(i) for i in range(600)) + "}"
        rt = self.rt(ids=ids)
        rt.execute("O.set_checkpoints_enabled(true)")
        self.assertFalse(self.poll(rt, 1)["checkpoints"]["known"])


if __name__ == "__main__":
    unittest.main()
