"""Opt-in discovery section `weapon_levels` (observer.lua + weapon_levels_observer.lua) and its Lua -> Python
contract (bridge.weapon_levels).
Mocked-SDK only (Lupa): a green run is NOT evidence that the live WeaponManager layout holds.

    .venv/Scripts/python.exe -I tests/test_weapon_levels.py
"""
from __future__ import annotations

import copy
import json
import pathlib
import re
import sys
import unittest
from unittest import mock

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from bridge.ipc import validate_observer_blob  # noqa: E402
from bridge.weapon_levels import (  # noqa: E402
    LOG as WL_LOG, PARK as WL_PARK, WeaponLevelsError, diff_weapon_levels, parse_snapshot_block,
    parse_weapon_levels,
)
import bridge.weapon_levels as weapon_levels_module  # noqa: E402
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE  # noqa: E402

LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"


def _code(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


def _wl_block(weapons, *, seq, known=True):
    return {"schema": "pragmata.weapon_levels/1", "known": known, "read_sequence": seq,
            "reads": 1, "error_count": 0 if known else 1,
            "weapons_total": len(weapons) if known else None,
            "weapons": [{"weapon_id": w, "level": l, "unlocked": False} for w, l in weapons]
            if known else []}


def _snap(key, block, seq, *, boot="b1"):
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": {"known": True, "resources": []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": [], "game_mode": copy.deepcopy(IN_GAMEPLAY_MODE), key: block}
    return validate_observer_blob(blob)


class WeaponParser(unittest.TestCase):
    def test_valid_and_bad(self):
        b = parse_weapon_levels(_wl_block([(1, 0), (2, 3)], seq=4))
        self.assertEqual(b.by_id()[2].level, 3)
        self.assertFalse(parse_weapon_levels(_wl_block([], seq=4, known=False)).known)
        for mutate in (lambda d: d["weapons"].append(dict(d["weapons"][0])),
                       lambda d: d["weapons"][0].update(unlocked=1),
                       lambda d: d.update(weapons_total=5)):
            d = _wl_block([(1, 0), (2, 3)], seq=4)
            mutate(d)
            with self.assertRaises(WeaponLevelsError):
                parse_weapon_levels(d)

    def test_increase_and_parks(self):
        a = _snap("weapon_levels", _wl_block([(1, 0), (2, 0)], seq=1), 1)
        b = _snap("weapon_levels", _wl_block([(1, 0), (2, 1)], seq=2), 2)
        step = diff_weapon_levels(a, b)
        self.assertEqual((step.action, [(c.weapon_id, c.old, c.new) for c in step.increases]),
                         (WL_LOG, [(2, 0, 1)]))
        down = _snap("weapon_levels", _wl_block([(1, 0), (2, 0)], seq=3), 3)
        self.assertEqual(diff_weapon_levels(b, down).reason, "state_discontinuity")
        title = _snap("weapon_levels", _wl_block([(1, 0), (2, 1)], seq=4), 4, boot="b2")
        self.assertEqual(diff_weapon_levels(a, title).action, WL_PARK)

    def test_no_previous_snapshot_parks_like_sibling_diffs(self):
        cur = _snap("weapon_levels", _wl_block([(1, 0)], seq=1), 1)
        step = diff_weapon_levels(None, cur)
        self.assertEqual((step.skipped, step.action, step.reason), (None, WL_PARK, "not_mode_qualified"))

    def test_parse_snapshot_block_reports_errors(self):
        good = _snap("weapon_levels", _wl_block([(1, 0)], seq=1), 1)
        block, err = parse_snapshot_block(good)
        self.assertEqual((block is not None, err), (True, None))
        bad_block = _wl_block([(1, 0)], seq=1)
        bad_block["weapons_total"] = 5
        block, err = parse_snapshot_block(_snap("weapon_levels", bad_block, 1))
        self.assertIsNone(block)
        self.assertIn("weapons_total", err)
        absent = _snap("other_key", {}, 1)
        self.assertEqual(parse_snapshot_block(absent), (None, None))

    def test_diff_parses_each_block_once(self):
        a = _snap("weapon_levels", _wl_block([(1, 0)], seq=1), 1)
        b = _snap("weapon_levels", _wl_block([(1, 1)], seq=2), 2)
        with mock.patch("bridge.weapon_levels.parse_weapon_levels",
                        wraps=weapon_levels_module.parse_weapon_levels) as spy:
            diff_weapon_levels(a, b)
        self.assertEqual(spy.call_count, 2)


FIXTURE = r"""
function sw_install(cfg)
  SW = { touch = 0, values = 0, units = cfg.units, levels = cfg.levels, calls = 0 }
  local types = registry.types
  local function td(n)
    local t = types[n]
    if t == nil then t = { get_full_name = function() return n end }; types[n] = t end
    return t
  end
  local function obj(n, v) v = v or {}; v.get_type_definition = function() return td(n) end; return v end
  local function fld(owner, n, t, static)
    return { get_name = function() return n end, get_type = function() return td(t) end,
      get_declaring_type = function() return td(owner) end,
      is_static = function() return static == true end, is_literal = function() return false end,
      get_data = function(self, o) SW.values = SW.values + 1; return o[n] end }
  end
  local function spec(owner, fs, list_fields)
    td(owner).get_field = function(self, n) if not fs[n] then return nil end return fld(owner, n, fs[n]) end
    if list_fields then
      td(owner).get_fields = function() local o = {}
        for n, t in pairs(list_fields) do o[#o + 1] = fld(owner, n, t) end
        return o end
    end
  end
  local M, S, U = 'app.StateManager', 'app.StateManager.SaveData', 'app.StateManager.Unit'
  local L = 'System.Collections.Generic.List`1<app.StateManager.Unit>'
  spec(M, { ['<savedata>k__BackingField'] = S }, { ['<savedata>k__BackingField'] = S })
  spec(S, { Units = L })
  spec(U, { Hash = 'System.UInt32', StateBits = 'System.UInt32' })
  spec(L, { _size = 'System.Int32', _version = 'System.Int32', _items = U .. '[]' })
  local W, T, I = 'app.WeaponManager', 'app.WeaponManager.PurchaseWeaponTable', 'app.PurchaseWeaponInfo'
  local WL = 'System.Collections.Generic.List`1<app.PurchaseWeaponInfo>'
  spec(W, { _PurchaseWeaponMainGame = T })
  spec(T, { List = WL }, { List = WL })
  spec(I, { _ID = 'System.UInt32', _Level = 'System.Int32', _Unlock = 'System.Boolean' })
  spec(WL, { _size = 'System.Int32', _version = 'System.Int32', _items = I .. '[]' })
  local function array(t, els)
    local a = obj(t .. '[]')
    a.get_size = function() return #els end
    a.get_element = function(self, i) SW.calls = SW.calls + 1; return els[i + 1] end
    return a
  end
  SW.build = function()
    local els = {}
    for i, u in ipairs(SW.units) do els[i] = obj(U, { Hash = u.hash, StateBits = u.bits }) end
    local l = obj(L, { _size = cfg.size or #els, _version = 1, _items = array(U, els) })
    registry.singletons[M] = obj(M, { ['<savedata>k__BackingField'] = obj(S, { Units = l }) })
    local ws = {}
    for i, w in ipairs(SW.levels) do ws[i] = obj(I, { _ID = w.id, _Level = w.level, _Unlock = false }) end
    local wl = obj(WL, { _size = #ws, _version = 1, _items = array(I, ws) })
    registry.singletons[W] = obj(W, { _PurchaseWeaponMainGame = obj(T, { List = wl }) })
  end
  SW.build()
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  local function touched(n)
    if type(n) == 'string' and (n:find('StateManager', 1, true) or n:find('WeaponManager', 1, true)) then
      SW.touch = SW.touch + 1 end
  end
  sdk.find_type_definition = function(n) touched(n); return fdt(n) end
  sdk.get_managed_singleton = function(n) touched(n); return gms(n) end
end
T = 0
os.clock = function() return T end
function sw_units(n, bits)
  local u = {}
  for i = 1, n do u[i] = { hash = 1000 + i, bits = bits or 0 } end
  return u
end
function sw_poll(times)
  for _ = 1, times do snap = O.build_snapshot(); T = T + 0.5 end
  return snap
end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, units=10, levels="{ {id=5, level=0}, {id=6, level=0} }", extra=""):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        rt.execute(f"sw_install({{ units = sw_units({units}), levels = {levels}{extra} }})")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def poll(self, rt, n):
        rt.execute(f"S = sw_poll({n})")
        return json.loads(rt.eval("E._json_encode(S)"))

    def test_flags_default_off_and_disabled_touches_nothing(self):
        self.assertRegex(_code(ENTRY), r"local WEAPON_LEVELS_ENABLED = false")
        rt = self.rt()
        doc = self.poll(rt, 3)
        self.assertNotIn("weapon_levels", doc)
        self.assertEqual(rt.eval("SW.touch"), 0)

    def test_weapon_levels_increase(self):
        rt = self.rt()
        rt.execute("O.set_weapon_levels_enabled(true)")
        d1 = self.poll(rt, 1)
        self.assertEqual(list(d1["weapon_levels"]), ["schema", "known", "read_sequence", "reads",
                                                     "error_count", "weapons_total", "weapons"])
        p1 = parse_weapon_levels(d1["weapon_levels"])
        self.assertEqual((p1.known, p1.weapons_total, p1.read_sequence), (True, 2, d1["sequence"]))
        rt.execute("SW.levels[2].level = 1; SW.build()")
        d2 = self.poll(rt, 2)

        def withmode(d):
            d = copy.deepcopy(d); d["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
            return validate_observer_blob(d)
        self.assertEqual(d2["weapon_levels"]["read_sequence"], d2["sequence"])
        step = diff_weapon_levels(withmode(d1), withmode(d2))
        self.assertEqual((step.action, [(c.weapon_id, c.old, c.new) for c in step.increases]),
                         (WL_LOG, [(6, 0, 1)]))


if __name__ == "__main__":
    unittest.main()
