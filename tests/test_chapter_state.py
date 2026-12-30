"""Opt-in `chapter_state` observer section (lua/autorun/pragmata_ap/chapter_state_observer.lua via observer.lua)
and its Lua -> Python contract (bridge.chapter_state parser + differ).

Mocked SDK only (Lupa): covers module logic and the JSON shape, not the live ChapterManager layout.

Run:  python -I -m unittest tests.test_chapter_state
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
from bridge.chapter_state import (  # noqa: E402
    LOG, PARK, STATUS_CLEARED, STATUS_RESET, STATUS_START, ChapterStateError, diff_chapter_state, guid_digest,
    is_fresh, parse_chapter_state,
)
from bridge.ipc import validate_observer_blob  # noqa: E402
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE, LOADING_MODE  # noqa: E402

LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
ENTRY = LUA_SRC / "pragmata_ap.lua"
OBSERVER = LUA_SRC / "pragmata_ap" / "observer.lua"
READER = LUA_SRC / "pragmata_ap" / "chapter_state_observer.lua"
CH_A, CH_B = 1111, 2222


def _code(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


def _ctx(chapter, status, flags, started=1, cleared=0, failed=0, guids=None):
    guids = guids or [f"00000000-0000-0000-0000-{chapter:08x}{i:04x}" for i in range(len(flags))]
    return {"chapter_hash": chapter, "status_hash": status, "started": started, "cleared": cleared,
            "failed": failed, "flag_count": len(flags), "flags": flags, "guid_digest": guid_digest(guids)}


def _block(contexts, *, seq, known=True, incomplete=False, truncated=False, version=3):
    if not known:
        return {"schema": "pragmata.chapter_state/1", "known": False, "version": None,
                "incomplete": True, "truncated": False, "read_sequence": seq, "reads": 1,
                "error_count": 1, "contexts_total": None, "digest": None, "contexts": []}
    return {"schema": "pragmata.chapter_state/1", "known": True, "version": version,
            "incomplete": incomplete, "truncated": truncated, "read_sequence": seq, "reads": 1,
            "error_count": 0, "contexts_total": len(contexts), "digest": "0000abcd",
            "contexts": contexts}


def _snap(contexts, seq, *, boot="b1", gm=None, block_seq=None, inv=None, **kw):
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": inv if inv is not None else {"known": True, "resources": []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": [], "game_mode": copy.deepcopy(gm or IN_GAMEPLAY_MODE),
            "chapter_state": _block(contexts, seq=block_seq or seq, **kw)}
    return validate_observer_blob(blob)


def base():
    return [_ctx(CH_A, STATUS_START, "010"), _ctx(CH_B, STATUS_START, "00")]


class Parser(unittest.TestCase):
    def test_valid_and_unknown(self):
        b = parse_chapter_state(_block(base(), seq=5))
        self.assertEqual(b.contexts[0].true_indices(), (1,))
        self.assertEqual(b.by_chapter()[CH_B].flag_count, 2)
        u = parse_chapter_state(_block([], seq=5, known=False))
        self.assertFalse(u.known)

    def test_rejections(self):
        good = _block(base(), seq=5)

        def bad(mutate):
            raw = copy.deepcopy(good)
            mutate(raw)
            with self.assertRaises(ChapterStateError):
                parse_chapter_state(raw)
        bad(lambda r: r.pop("digest"))
        bad(lambda r: r.update(schema="x"))
        bad(lambda r: r.update(known=1))
        bad(lambda r: r.update(read_sequence=0))
        bad(lambda r: r.update(contexts_total=3))
        bad(lambda r: r["contexts"][0].update(flags="0x1"))
        bad(lambda r: r["contexts"][0].update(flag_count=9))
        bad(lambda r: r["contexts"][0].update(guid_digest="XYZ"))
        bad(lambda r: r["contexts"][1].update(chapter_hash=CH_A))
        bad(lambda r: r["contexts"][0].update(started=True))
        bad(lambda r: r["contexts"][0].update(extra=1))
        unknown = _block([], seq=5, known=False)
        unknown["version"] = 1
        with self.assertRaises(ChapterStateError):
            parse_chapter_state(unknown)


class Differ(unittest.TestCase):
    def step(self, cur_ctxs, **kw):
        return diff_chapter_state(_snap(base(), 10), _snap(cur_ctxs, 12), **kw)

    def test_logged_transitions(self):
        cur = [_ctx(CH_A, STATUS_CLEARED, "011", cleared=1), _ctx(CH_B, STATUS_START, "00")]
        step = self.step(cur)
        self.assertEqual((step.action, step.reason, step.mode_qualified), (LOG, "ok", True))
        self.assertEqual(sorted((t.kind, t.chapter_hash, t.index) for t in step.transitions),
                         [("cleared", CH_A, None), ("flag", CH_A, 2), ("status", CH_A, None)])

    def test_no_change_is_empty_log(self):
        step = self.step(base())
        self.assertEqual((step.action, step.transitions), (LOG, ()))

    def test_parks(self):
        gm_load = copy.deepcopy(LOADING_MODE)
        cur = [_ctx(CH_A, STATUS_START, "011"), _ctx(CH_B, STATUS_START, "00")]
        loading = diff_chapter_state(_snap(base(), 10), _snap(cur, 12, gm=gm_load))
        self.assertEqual((loading.action, loading.reason, len(loading.transitions)), (PARK, "not_mode_qualified", 1))
        other_boot = diff_chapter_state(_snap(base(), 10), _snap(cur, 12, boot="b2"))
        self.assertEqual(other_boot.reason, "not_mode_qualified")
        self.assertEqual(diff_chapter_state(None, _snap(cur, 12)).reason, "not_mode_qualified")
        # discontinuities: context added, GUID mapping changed, flag cleared, counter decreased, incomplete
        added = base() + [_ctx(3333, STATUS_START, "0")]
        self.assertEqual(self.step(added).reason, "state_discontinuity")
        remapped = [_ctx(CH_A, STATUS_START, "010", guids=["x-g"] * 3), base()[1]]
        self.assertEqual(self.step(remapped).reason, "state_discontinuity")
        self.assertEqual(self.step([_ctx(CH_A, STATUS_START, "000"), base()[1]]).reason, "state_discontinuity")
        self.assertEqual(self.step([_ctx(CH_A, STATUS_START, "010", started=0), base()[1]]).reason,
                         "state_discontinuity")
        inc = diff_chapter_state(_snap(base(), 10), _snap(base(), 12, incomplete=True))
        self.assertEqual(inc.reason, "state_discontinuity")
        # bulk (a load flipping many flags / statuses at once)
        many = [_ctx(CH_A, STATUS_CLEARED, "111", started=2, cleared=1), _ctx(CH_B, STATUS_CLEARED, "11")]
        self.assertEqual(self.step(many).reason, "ok")   # 6 transitions but only 2 contexts: not bulk
        b5 = [_ctx(c, STATUS_START, "0") for c in (1, 2, 3, 4)]
        a5 = [_ctx(c, STATUS_CLEARED, "1", cleared=1) for c in (1, 2, 3, 4)]
        bulk = diff_chapter_state(_snap(b5, 10), _snap(a5, 12))
        self.assertEqual((bulk.action, bulk.reason, bulk.bulk), (PARK, "bulk_change", True))
        self.assertEqual(diff_chapter_state(_snap(b5, 10), _snap(a5, 12), max_changes=20).reason, "ok")

    def test_level_transition_clear_accepted(self):
        # boss/sector clear during a non-playable transition: inventory readable, 2 contexts change
        inv = {"known": True, "resources": [{"id": 1, "known": True, "quantity": 1}]}
        prev = _snap(base(), 10, inv=inv)
        cur = [_ctx(CH_A, STATUS_CLEARED, "010", cleared=1), _ctx(CH_B, STATUS_CLEARED, "00", cleared=1)]
        step = diff_chapter_state(prev, _snap(cur, 12, gm=copy.deepcopy(LOADING_MODE), inv=inv))
        self.assertEqual((step.action, step.reason, step.tolerant, step.mode_qualified), (LOG, "ok", True, True))
        # inventory unreadable at the title -> still parked
        title = diff_chapter_state(prev, _snap(cur, 12, gm=copy.deepcopy(LOADING_MODE)))
        self.assertEqual((title.action, title.reason), (PARK, "not_mode_qualified"))
        # title reset pattern even with a readable inventory
        reset = [_ctx(CH_A, STATUS_RESET, "010"), _ctx(CH_B, STATUS_START, "00")]
        r = diff_chapter_state(prev, _snap(reset, 12, gm=copy.deepcopy(LOADING_MODE), inv=inv))
        self.assertEqual(r.action, PARK)
        # counter decrease -> discontinuity -> parked
        dec = diff_chapter_state(_snap([_ctx(CH_A, STATUS_CLEARED, "010", cleared=1), base()[1]], 10, inv=inv),
                                 _snap(base(), 12, gm=copy.deepcopy(LOADING_MODE), inv=inv))
        self.assertEqual(dec.action, PARK)
        # more than 3 contexts changed -> parked (bulk restore)
        b5 = [_ctx(c, STATUS_START, "0") for c in (1, 2, 3, 4)]
        a5 = [_ctx(c, STATUS_CLEARED, "1", cleared=1) for c in (1, 2, 3, 4)]
        bulk = diff_chapter_state(_snap(b5, 10, inv=inv), _snap(a5, 12, gm=copy.deepcopy(LOADING_MODE), inv=inv))
        self.assertEqual(bulk.action, PARK)
        # other boot -> parked
        ob = diff_chapter_state(prev, _snap(cur, 12, boot="b2", gm=copy.deepcopy(LOADING_MODE), inv=inv))
        self.assertEqual(ob.action, PARK)

    def test_training_sim_parks(self):
        sim_inv = {"known": True, "resources": [{"id": 2870192522, "known": True, "quantity": 1}]}
        cur = [_ctx(CH_A, STATUS_CLEARED, "010", cleared=1), base()[1]]
        step = diff_chapter_state(_snap(base(), 10), _snap(cur, 12, inv=sim_inv))
        self.assertEqual((step.action, step.reason), (PARK, "training_sim"))

    def test_training_sim_signals(self):
        from bridge.training_sim import SIM_SUB_MODE_HASH, in_training_sim

        def campaign(sub, known=True):
            return {"schema": "pragmata.campaign_state/1", "known": known, "read_sequence": 1, "reads": 1,
                    "error_count": 0, "fields": {"sub_mode_hash": sub} if known else {}, "unresolved": []}
        real = {"known": True, "resources": [{"id": 2870192522, "known": True, "quantity": 2}]
                + [{"id": 1000 + i, "known": True, "quantity": 1} for i in range(8)]}
        self.assertEqual(SIM_SUB_MODE_HASH, 350128738)
        self.assertTrue(in_training_sim({"inventory": real, "campaign_state": campaign(350128738)}))
        # the sentinel is ALSO in the real inventory: with > 4 resources and the normal sub-mode -> not in sim
        self.assertFalse(in_training_sim({"inventory": real, "campaign_state": campaign(1857826560)}))
        self.assertFalse(in_training_sim({"inventory": real, "campaign_state": campaign(350128738, known=False)}))
        self.assertFalse(in_training_sim({"campaign_state": {"known": True, "fields": {"sub_mode_hash": True}}}))
        cur = [_ctx(CH_A, STATUS_CLEARED, "010", cleared=1), base()[1]]
        cur_snap = _snap(cur, 12, inv=real)
        raw = dict(cur_snap.raw, campaign_state=campaign(350128738))
        step = diff_chapter_state(_snap(base(), 10, inv=real), validate_observer_blob(raw))
        self.assertEqual((step.action, step.reason), (PARK, "training_sim"))

    def test_skips(self):
        cur = _snap(base(), 12)
        stale = _snap(base(), 12, block_seq=9)
        self.assertFalse(is_fresh(stale))
        self.assertEqual(diff_chapter_state(_snap(base(), 10), stale).skipped, "stale_block")
        self.assertEqual(diff_chapter_state(stale, cur).skipped, "stale_block")
        unknown = _snap([], 12, known=False)
        self.assertEqual(diff_chapter_state(_snap(base(), 10), unknown).skipped, "untrusted_current")


class StaticChecks(unittest.TestCase):
    def test_default_off_and_field_only(self):
        entry, obs, mod = _code(ENTRY), _code(OBSERVER), _code(READER)
        self.assertRegex(entry, r"local CHAPTER_STATE_ENABLED\s*=\s*false")
        self.assertIn("observer.set_chapter_state_enabled(CHAPTER_STATE_ENABLED)", entry)
        self.assertRegex(obs, r"local _chapter_state_enabled\s*=\s*false")
        for path in (OBSERVER, READER):
            self.assertNotRegex(_code(path), r"set_chapter_state_enabled\(\s*true")
        elines = entry.splitlines()
        hits = [i for i, ln in enumerate(elines) if re.search(r"set_chapter_state_enabled\(\s*true", ln)]
        self.assertEqual(len(hits), 1)
        self.assertTrue(any(re.match(r"^\s*if\s+FILAMENT_ASSIST_ENABLED\s+then\s*$", elines[j])
                            for j in range(max(0, hits[0] - 3), hits[0])), elines[hits[0]])
        self.assertRegex(entry, r"local FILAMENT_ASSIST_ENABLED\s*=\s*false")
        allowed = {"get_full_name", "get_type_definition", "get_field", "get_fields", "get_name",
                   "get_declaring_type", "get_type", "is_static", "is_literal", "get_data",
                   "get_size", "get_element", "get_address", "byte", "match", "lower", "format"}
        self.assertEqual(set(re.findall(r":(\w+)\(", mod)) - allowed, set())
        self.assertEqual(set(re.findall(r"sdk\.(\w+)", mod)), {"find_type_definition", "get_managed_singleton"})
        for bad in (r"set_field", r"(?<!p)call\(", r"hook", r"\bio\.", r"\bos\.", r"create_instance"):
            self.assertIsNone(re.search(bad, mod), bad)


FIXTURE = r"""
function cs_install(cfg)
  CS = { touch = 0, values = 0 }
  local types = registry.types
  local function td(n)
    local t = types[n]
    if t == nil then t = { get_full_name = function() return n end }; types[n] = t end
    return t
  end
  local function obj(n, v) v = v or {}; v.get_type_definition = function() return td(n) end; return v end
  local manager, context = 'app.ChapterManager', 'app.ChapterFlagContext'
  local progress, flag = context .. '.ChapterProgressFlag', 'app.ChapterFlagID'
  local dict = 'System.Collections.Generic.Dictionary`2<System.UInt32,' .. context .. '>'
  local entry = 'System.Collections.Generic.Dictionary`2.Entry<System.UInt32,' .. context .. '>'
  local ea = entry .. '[]'
  local specs = { [manager] = { _ChapterFlagContextsDict = dict },
    [dict] = { _count = 'System.Int32', _freeCount = 'System.Int32', _version = 'System.Int32', _entries = ea },
    [entry] = { hashCode = 'System.UInt32', key = 'System.UInt32', value = context },
    [context] = { ChapterIDHash = 'System.UInt32', CurrentStatusHash = 'System.UInt32',
      _ProgressFlags = progress .. '[]', StartedCount = 'System.Int32', ClearedCount = 'System.Int32',
      FailedCount = 'System.Int32' },
    [progress] = { _FlagId = flag, _Flag = 'System.Boolean' }, [flag] = { _Guid = 'System.Guid' } }
  local function fld(owner, n, t)
    return { get_name = function() return n end, get_type = function() return td(t) end,
      get_declaring_type = function() return td(owner) end,
      is_static = function() return false end, is_literal = function() return false end,
      get_data = function(self, o) CS.values = CS.values + 1; return o[n] end }
  end
  for owner, fs in pairs(specs) do
    td(owner).get_field = function(self, n) if not fs[n] then return nil end return fld(owner, n, fs[n]) end
    td(owner).get_fields = function()
      local a = {}
      for n, t in pairs(fs) do a[#a + 1] = fld(owner, n, t) end
      return a
    end
  end
  CS.rows = cfg.rows
  CS.build = function()
    local els = {}
    for ci, row in ipairs(CS.rows) do
      local flags = obj(progress .. '[]')
      flags.get_size = function() return #row.flags end
      flags.get_element = function(self, j)
        local g = Mock.guid({ ci, 0, 0, 0, 0, 0, 0, 0, j, 0, 0, 0, 0, 0, 0, 0 })
        g.get_type_definition = function() return td('System.Guid') end
        return obj(progress, { _FlagId = obj(flag, { _Guid = g }), _Flag = row.flags[j + 1] })
      end
      local c = obj(context, { ChapterIDHash = row.chapter, CurrentStatusHash = row.status,
        StartedCount = row.started or 0, ClearedCount = row.cleared or 0, FailedCount = row.failed or 0,
        _ProgressFlags = flags })
      els[ci] = obj(entry, { hashCode = row.chapter, key = row.chapter, value = c })
    end
    local array = obj(ea)
    array.get_size = function() return #els end
    array.get_element = function(self, i) return els[i + 1] end
    local d = obj(dict, { _count = cfg.count or #els, _freeCount = 0, _version = 4, _entries = array })
    CS.mgr = obj(manager, { _ChapterFlagContextsDict = d })
    registry.singletons[manager] = CS.mgr
  end
  CS.build()
  local fdt, gms = sdk.find_type_definition, sdk.get_managed_singleton
  local function touched(n) if type(n) == 'string' and n:find('Chapter', 1, true) then CS.touch = CS.touch + 1 end end
  sdk.find_type_definition = function(n) touched(n); return fdt(n) end
  sdk.get_managed_singleton = function(n) touched(n); return gms(n) end
end
T = 0
os.clock = function() return T end
"""

ROWS = ("{ {chapter=1111, status=2098060668, started=1, flags={false,true,false}},"
        " {chapter=2222, status=2098060668, flags={false,false}} }")


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class LuaBehaviour(unittest.TestCase):
    def rt(self, rows=ROWS, extra=""):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src, tst = (str(p).replace("\\", "/") for p in (LUA_SRC, LUA_TEST))
        rt.execute(f'package.path = "{src}/?.lua;{tst}/?.lua;" .. package.path')
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.execute("Mock = require('mock_sdk'); registry = { types = {}, singletons = {} }; Mock.install(registry)")
        rt.execute(FIXTURE)
        rt.execute(f"cs_install({{ rows = {rows}{extra} }})")
        rt.execute("O = require('pragmata_ap.observer'); E = require('pragmata_ap')")
        return rt

    def snap(self, rt):
        rt.execute("snap = O.build_snapshot()")
        return json.loads(rt.eval("E._json_encode(snap)"))

    def test_disabled_omits_key_and_touches_nothing(self):
        rt = self.rt()
        doc = self.snap(rt)
        self.assertNotIn("chapter_state", doc)
        self.assertEqual(rt.eval("CS.touch"), 0)

    def test_enabled_block_parses_and_is_throttled(self):
        rt = self.rt()
        rt.execute("O.set_chapter_state_enabled(true)")
        d1 = self.snap(rt)
        block = d1["chapter_state"]
        self.assertEqual(list(block), ["schema", "known", "version", "incomplete", "truncated",
                                       "read_sequence", "reads", "error_count", "contexts_total",
                                       "digest", "contexts"])
        parsed = parse_chapter_state(block)
        self.assertEqual((parsed.known, parsed.version, parsed.read_sequence), (True, 4, d1["sequence"]))
        a = parsed.by_chapter()[CH_A]
        self.assertEqual((a.status_hash, a.started, a.flags), (STATUS_START, 1, "010"))
        self.assertEqual(a.guid_digest, block["contexts"][0]["guid_digest"])
        # Within 1 s: no new engine read; the same block (old read_sequence) is re-emitted.
        rt.execute("CS.touch = 0; T = 0.5")
        d2 = self.snap(rt)
        self.assertEqual(rt.eval("CS.touch"), 0)
        self.assertEqual(d2["chapter_state"]["read_sequence"], d1["sequence"])
        self.assertNotEqual(d2["chapter_state"]["read_sequence"], d2["sequence"])
        # After 1 s: re-read, stamped with the new sequence, change visible.
        rt.execute("CS.rows[1].flags[3] = true; CS.rows[1].status = 171426688; CS.build(); T = 1.5")
        d3 = self.snap(rt)
        self.assertEqual(d3["chapter_state"]["read_sequence"], d3["sequence"])
        self.assertEqual(d3["chapter_state"]["reads"], 2)
        s1, s3 = validate_observer_blob(self._with_mode(d1)), validate_observer_blob(self._with_mode(d3))
        step = diff_chapter_state(s1, s3)
        self.assertEqual((step.action, step.reason), (LOG, "ok"))
        self.assertEqual(sorted((t.kind, t.index) for t in step.transitions), [("flag", 2), ("status", None)])
        self.assertEqual(step.transitions[0].chapter_hash, CH_A)
        self.assertIn(STATUS_CLEARED, [t.new for t in step.transitions])

    @staticmethod
    def _with_mode(doc):
        doc = copy.deepcopy(doc)
        doc["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
        return doc

    def test_failed_read_is_unknown_and_counted(self):
        rt = self.rt(extra=", count = 129")
        rt.execute("O.set_chapter_state_enabled(true)")
        doc = self.snap(rt)
        block = doc["chapter_state"]
        parsed = parse_chapter_state(block)
        self.assertEqual((parsed.known, parsed.incomplete, parsed.error_count), (False, True, 1))
        self.assertEqual(doc["errors"].get("chapter_state_unavailable"), 1)

    def test_absent_progress_array_is_incomplete(self):
        rt = self.rt()
        rt.execute("O.set_chapter_state_enabled(true)")
        # a context without a progress array: nil _ProgressFlags on the second entry
        rt.execute("CS.build(); local e = CS.mgr._ChapterFlagContextsDict._entries:get_element(1);"
                   " e.value._ProgressFlags = nil")
        doc = self.snap(rt)
        parsed = parse_chapter_state(doc["chapter_state"])
        self.assertEqual((parsed.known, parsed.incomplete), (True, True))
        self.assertEqual(parsed.contexts[1].flags, "")


if __name__ == "__main__":
    unittest.main()
