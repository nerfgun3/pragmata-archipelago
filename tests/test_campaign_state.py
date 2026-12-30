"""Opt-in `campaign_state` observer section + bridge.campaign_state parser/differ (mocked SDK).

    .venv/Scripts/python.exe -I tests/test_campaign_state.py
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
from bridge.campaign_state import (  # noqa: E402
    LOG, PARK, CampaignStateError, diff_campaign_state, is_fresh, parse_campaign_state,
)
from bridge.ipc import validate_observer_blob  # noqa: E402
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE, LOADING_MODE  # noqa: E402

LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"
OBSERVER = LUA_SRC / "pragmata_ap" / "observer.lua"
READER = LUA_SRC / "pragmata_ap" / "campaign_state_observer.lua"
KEYS = ["total_clear_count", "ngp_cleared", "cp_cleared", "campaign_hash", "sub_mode_hash",
        "inherit_mode_hash", "playthrough_count"]


def _code(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


def _fields(clear=0, ngp=False):
    return {"total_clear_count": clear, "ngp_cleared": ngp, "cp_cleared": False,
            "campaign_hash": 5, "sub_mode_hash": 6, "inherit_mode_hash": 7, "playthrough_count": 1}


def _block(fields, *, seq, known=True):
    if not known:
        return {"schema": "pragmata.campaign_state/1", "known": False, "read_sequence": seq,
                "reads": 1, "error_count": 1, "fields": {}, "unresolved": []}
    return {"schema": "pragmata.campaign_state/1", "known": True, "read_sequence": seq, "reads": 1,
            "error_count": 0, "fields": fields, "unresolved": [k for k in KEYS if k not in fields]}


def _snap(fields, seq, *, boot="b1", gm=None, block_seq=None, inv=True, **kw):
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": {"known": True, "resources": [{"id": 1, "quantity": 1}] if inv else []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": [], "game_mode": copy.deepcopy(gm or IN_GAMEPLAY_MODE),
            "campaign_state": _block(fields, seq=block_seq or seq, **kw)}
    return validate_observer_blob(blob)


class Parser(unittest.TestCase):
    def test_valid_partial_unknown(self):
        b = parse_campaign_state(_block(_fields(2), seq=3))
        self.assertEqual(b.get("total_clear_count"), 2)
        part = parse_campaign_state(_block({"total_clear_count": 0}, seq=3))
        self.assertEqual(len(part.unresolved), 6)
        self.assertFalse(parse_campaign_state(_block({}, seq=3, known=False)).known)

    def test_rejections(self):
        good = _block(_fields(), seq=3)

        def bad(mutate):
            raw = copy.deepcopy(good)
            mutate(raw)
            with self.assertRaises(CampaignStateError):
                parse_campaign_state(raw)
        bad(lambda r: r.pop("fields"))
        bad(lambda r: r.update(schema="x"))
        bad(lambda r: r["fields"].update(total_clear_count=True))
        bad(lambda r: r["fields"].update(ngp_cleared=1))
        bad(lambda r: r["fields"].update(extra=1))
        bad(lambda r: r["unresolved"].append("ngp_cleared"))
        bad(lambda r: r.update(read_sequence=0))


class Differ(unittest.TestCase):
    def test_increase_logged(self):
        step = diff_campaign_state(_snap(_fields(0), 10), _snap(_fields(1), 12))
        self.assertEqual((step.action, step.events), (LOG, ("game_clear_increase",)))
        flag = diff_campaign_state(_snap(_fields(1), 10), _snap(_fields(1, ngp=True), 12))
        self.assertEqual(flag.events, ("game_clear_increase",))
        self.assertEqual(diff_campaign_state(_snap(_fields(1), 10), _snap(_fields(1), 12)).events, ())

    def test_transition_tolerant(self):
        step = diff_campaign_state(_snap(_fields(0), 10),
                                   _snap(_fields(1), 12, gm=copy.deepcopy(LOADING_MODE)))
        self.assertEqual((step.action, step.tolerant, step.events), (LOG, True, ("game_clear_increase",)))

    def test_parks(self):
        load_no_inv = diff_campaign_state(_snap(_fields(0), 10),
                                          _snap(_fields(1), 12, gm=copy.deepcopy(LOADING_MODE), inv=False))
        self.assertEqual((load_no_inv.action, load_no_inv.reason), (PARK, "not_mode_qualified"))
        down = diff_campaign_state(_snap(_fields(2), 10), _snap(_fields(0), 12))
        self.assertEqual(down.reason, "state_discontinuity")
        self.assertEqual(diff_campaign_state(_snap(_fields(0), 10), _snap(_fields(1), 12, boot="b2")).action, PARK)
        self.assertEqual(diff_campaign_state(None, _snap(_fields(1), 12)).reason, "not_mode_qualified")

    def test_skips(self):
        stale = _snap(_fields(), 12, block_seq=9)
        self.assertFalse(is_fresh(stale))
        self.assertEqual(diff_campaign_state(_snap(_fields(), 10), stale).skipped, "stale_block")
        self.assertEqual(diff_campaign_state(_snap(_fields(), 10), _snap({}, 12, known=False)).skipped,
                         "untrusted_current")


class StaticChecks(unittest.TestCase):
    def test_default_off_and_field_only(self):
        entry, obs, mod = _code(ENTRY), _code(OBSERVER), _code(READER)
        self.assertRegex(entry, r"local CAMPAIGN_STATE_ENABLED\s*=\s*false")
        self.assertIn("observer.set_campaign_state_enabled(CAMPAIGN_STATE_ENABLED)", entry)
        self.assertRegex(obs, r"local _campaign_state_enabled\s*=\s*false")
        for path in (ENTRY, OBSERVER, READER):
            if path != ENTRY:
                self.assertNotRegex(_code(path), r"set_campaign_state_enabled\(\s*true")
        # entry: only the flag-guarded enables of the weapon features (default-off flags) may turn it on
        guard = re.compile(r"^\s*if\s+(WEAPON_DROP_RULE_ENABLED or WEAPON_SIM_VANILLA_ENABLED|WEAPON_STATE_GUARD_ENABLED|RED_GATE_SYNC_ENABLED)\s+then\s*$")
        elines = entry.splitlines()
        hits = [i for i, ln in enumerate(elines) if re.search(r"set_campaign_state_enabled\(\s*true", ln)]
        self.assertEqual(len(hits), 3)
        for i in hits:
            self.assertTrue(any(guard.match(elines[j]) for j in range(max(0, i - 3), i)), elines[i])
        for flag in ("WEAPON_DROP_RULE_ENABLED", "WEAPON_SIM_VANILLA_ENABLED", "WEAPON_STATE_GUARD_ENABLED", "RED_GATE_SYNC_ENABLED"):
            self.assertRegex(entry, r"local " + flag + r"\s*=\s*false")
        allowed = {"get_full_name", "get_type_definition", "get_field", "get_name",
                   "get_declaring_type", "get_type", "is_static", "is_literal", "get_data"}
        self.assertEqual(set(re.findall(r":(\w+)\(", mod)) - allowed, set())
        self.assertEqual(set(re.findall(r"sdk\.(\w+)", mod)), {"find_type_definition", "get_managed_singleton"})
        self.assertEqual(len(re.findall(r"\bpcall\(", mod)), 1)
        for bad in (r"set_field", r"(?<!p)call\(", r"hook", r"\bio\.", r"\bos\.", r"create_instance"):
            self.assertIsNone(re.search(bad, mod), bad)


FIXTURE = r"""
function cs_install(cfg)
  CS = { touch = 0 }
  local types = registry.types
  local function td(n)
    local t = types[n]
    if t == nil then t = { get_full_name = function() return n end }; types[n] = t end
    return t
  end
  local mgr = 'app.CampaignManager'
  local specs = { TotalCampaignClearCount = 'System.Int32', isNewGamePlusCleared = 'System.Boolean',
    CurrentCampaignHash = 'System.UInt32', CurrentCampaignSubModeHash = 'System.UInt32' }
  local function fld(n, t)
    return { get_name = function() return n end, get_type = function() return td(t) end,
      get_declaring_type = function() return td(mgr) end,
      is_static = function() return false end, is_literal = function() return false end,
      get_data = function(self, o) return o[n] end }
  end
  td(mgr).get_field = function(self, n)
    if cfg.plain and specs[n] then return fld(n, specs[n]) end
    local p = n:match('^<(.+)>k__BackingField$')
    if not cfg.plain and p and specs[p] then return fld(n, specs[p]) end
    return nil
  end
  CS.obj = { get_type_definition = function() return td(mgr) end }
  local vals = { TotalCampaignClearCount = 0, isNewGamePlusCleared = false, CurrentCampaignHash = 11,
    CurrentCampaignSubModeHash = 12 }
  for p, v in pairs(vals) do CS.obj[cfg.plain and p or ('<' .. p .. '>k__BackingField')] = v end
  CS.set = function(p, v) CS.obj[cfg.plain and p or ('<' .. p .. '>k__BackingField')] = v end
  if cfg.bad then CS.set('TotalCampaignClearCount', -4) end
  registry.singletons[mgr] = CS.obj
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  local function touched(n) if n == mgr then CS.touch = CS.touch + 1 end end
  sdk.find_type_definition = function(n) touched(n); return fdt(n) end
  sdk.get_managed_singleton = function(n) touched(n); return gms(n) end
end
T = 0
os.clock = function() return T end
"""


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, extra=""):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        rt.execute("cs_install({ " + extra + " })")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def snap(self, rt):
        rt.execute("snap = O.build_snapshot()")
        return json.loads(rt.eval("E._json_encode(snap)"))

    @staticmethod
    def _with_mode(doc):
        doc = copy.deepcopy(doc)
        doc["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
        doc["inventory"] = {"known": True, "resources": [{"id": 1, "quantity": 1}]}
        return doc

    def test_disabled_omits_key_and_touches_nothing(self):
        rt = self.rt()
        self.assertFalse(rt.eval("O.campaign_state_enabled()"))
        self.assertNotIn("campaign_state", self.snap(rt))
        self.assertEqual(rt.eval("CS.touch"), 0)

    def test_enabled_resolves_both_spellings_throttles_and_diffs(self):
        for plain in ("true", "false"):
            rt = self.rt(f"plain = {plain}")
            rt.execute("O.set_campaign_state_enabled(true)")
            d1 = self.snap(rt)
            self.assertEqual(list(d1["campaign_state"]), ["schema", "known", "read_sequence", "reads",
                                                          "error_count", "fields", "unresolved"])
            b = parse_campaign_state(d1["campaign_state"])
            self.assertEqual((b.known, b.get("total_clear_count"), b.get("campaign_hash")), (True, 0, 11))
            self.assertEqual(set(b.unresolved), {"cp_cleared", "inherit_mode_hash", "playthrough_count"})
            rt.execute("CS.touch = 0; T = 0.5")
            d2 = self.snap(rt)
            self.assertEqual(rt.eval("CS.touch"), 0)
            self.assertNotEqual(d2["campaign_state"]["read_sequence"], d2["sequence"])
            rt.execute("CS.set('TotalCampaignClearCount', 1); T = 1.5")
            d3 = self.snap(rt)
            step = diff_campaign_state(validate_observer_blob(self._with_mode(d1)),
                                       validate_observer_blob(self._with_mode(d3)))
            self.assertEqual((step.action, step.events), (LOG, ("game_clear_increase",)))

    def test_bad_value_is_unknown_and_counted(self):
        rt = self.rt("plain = true, bad = true")
        rt.execute("O.set_campaign_state_enabled(true)")
        doc = self.snap(rt)
        b = parse_campaign_state(doc["campaign_state"])
        self.assertEqual((b.known, b.error_count), (False, 1))
        self.assertEqual(doc["errors"].get("campaign_state_unavailable"), 1)


if __name__ == "__main__":
    unittest.main()
