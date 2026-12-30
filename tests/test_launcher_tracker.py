"""launcher/tracker.py: sector/area grouping, status, journal read-only access, receipts mapping, logic caching."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from launcher import tracker as T  # noqa: E402

PID = "123-Slot"
REAL_SESSION_DIR = T.session_dir


def make_journal(path, confirmed=(), pending=(), receipts=()):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE checks (location_id INTEGER PRIMARY KEY, state TEXT NOT NULL, first_seen REAL, updated_at REAL)")
    con.execute("CREATE TABLE receipts (idx INTEGER PRIMARY KEY, item_id INTEGER NOT NULL, location_id INTEGER, sender_player INTEGER, flags INTEGER, received_at REAL)")
    for l in confirmed:
        con.execute("INSERT INTO checks VALUES (?, 'confirmed', 0, 0)", (l,))
    for l in pending:
        con.execute("INSERT INTO checks VALUES (?, 'pending', 0, 0)", (l,))
    for idx, it in receipts:
        con.execute("INSERT INTO receipts VALUES (?, ?, 0, 1, 0, 0)", (idx, it))
    con.commit()
    con.close()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.st = T._static(ROOT)
        locs = cls.st["catalog"]["locations"]
        cls.by_region = {}
        for l in locs:
            if l.get("default_enabled"):
                cls.by_region.setdefault(l["region"], []).append(int(l["ap_code"]))
        cls.sample = (cls.by_region["st40"][:3] + cls.by_region["cabin_or_story"][:2] + cls.by_region["st30"][:2])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sdir = self.root / PID
        self.sdir.mkdir()
        p = mock.patch.object(T, "session_dir", lambda repo, pid: self.root / pid)
        p.start()
        self.addCleanup(p.stop)
        T._LOGIC_CACHE.clear()

    def info(self, ids=None, **kw):
        d = {"seed": "123", "slot": "Slot", "location_ids": ids if ids is not None else self.sample, "written_at": 1.0}
        d.update(kw)
        (self.sdir / T.SLOT_INFO).write_text(json.dumps(d), encoding="utf-8")


class BuildTests(Base):
    def test_no_slot_info(self):
        r = T.build(ROOT, PID, logic=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "no_slot_info")
        self.assertTrue(r["text"])

    def test_statuses_and_totals(self):
        self.info()
        done = self.sample[0]
        reach = self.sample[1]
        make_journal(self.sdir / "journal.sqlite", confirmed=[done], pending=[self.sample[2]])
        calls = []

        def logic(info, received):
            calls.append(received)
            return {"ok": True, "reachable": [reach], "needs": {str(self.sample[3]): ["Red Gate Key"]}}
        r = T.build(ROOT, PID, logic=logic)
        self.assertTrue(r["ok"])
        flat = {c["id"]: c for s in r["sectors"] for a in s["areas"] for c in a["checks"]}
        self.assertEqual(set(flat), set(self.sample))
        self.assertEqual(flat[done]["status"], "done")
        self.assertEqual(flat[reach]["status"], "logic")
        self.assertEqual(flat[self.sample[2]]["status"], "locked")  # a pending (unconfirmed) check is not done
        self.assertEqual(flat[self.sample[3]]["needs"], ["Red Gate Key"])
        t = r["totals"]
        self.assertEqual((t["total"], t["done"], t["logic"], t["locked"]), (len(self.sample), 1, 1, len(self.sample) - 2))
        for s in r["sectors"]:
            self.assertEqual(s["total"], sum(a["total"] for a in s["areas"]))
            for a in s["areas"]:
                self.assertEqual(a["total"], a["done"] + a["logic"] + a["locked"])

    def test_sector_order_and_sorting(self):
        self.info()
        r = T.build(ROOT, PID, logic=lambda i, rc: {"ok": True, "reachable": self.sample[:1], "needs": {}})
        keys = [s["key"] for s in r["sectors"]]
        self.assertEqual(keys, sorted(keys, key=T.SECTOR_ORDER.index))
        self.assertIn("shelter", keys)
        for s in r["sectors"]:
            for a in s["areas"]:
                order = [{"logic": 0, "locked": 1, "unknown": 1, "done": 2}[c["status"]] for c in a["checks"]]
                self.assertEqual(order, sorted(order))

    def test_logic_off_gives_unknown(self):
        self.info()
        r = T.build(ROOT, PID, logic=False)
        self.assertTrue(r["ok"])
        self.assertFalse(r["logic"]["ok"])
        self.assertEqual(r["totals"]["logic"] + r["totals"]["locked"], 0)
        self.assertEqual({c["status"] for s in r["sectors"] for a in s["areas"] for c in a["checks"]}, {"unknown"})

    def test_logic_exception_is_contained(self):
        self.info()

        def boom(i, r):
            raise RuntimeError("child died")
        r = T.build(ROOT, PID, logic=boom)
        self.assertTrue(r["ok"])
        self.assertEqual(r["logic"]["error"], "logic_failed")
        self.assertEqual(r["logic"]["text"], T.LOGIC_PLAIN)     # plain text for the player, no reason code or exception
        self.assertNotIn("logic_failed", r["logic"]["text"])
        self.assertIn("child died", r["logic"]["detail"])

    def test_unknown_location_ids_skipped(self):
        self.info(ids=self.sample + [5])
        r = T.build(ROOT, PID, logic=False)
        self.assertEqual(r["totals"]["total"], len(self.sample))

    def test_journal_missing_and_synthetic_receipts_skipped(self):
        self.assertEqual(T.read_journal(self.sdir), (set(), []))
        make_journal(self.sdir / "journal.sqlite", confirmed=[1, 2], receipts=[(1, 10), (2, 11), (1 << 40, 12), ((1 << 41) + 1, 13)])
        done, rec = T.read_journal(self.sdir)
        self.assertEqual(done, {1, 2})
        self.assertEqual(rec, [(1, 10), (2, 11)])

    def test_journal_is_opened_read_only(self):
        make_journal(self.sdir / "journal.sqlite", confirmed=[1])
        before = (self.sdir / "journal.sqlite").read_bytes()
        T.read_journal(self.sdir)
        self.assertEqual((self.sdir / "journal.sqlite").read_bytes(), before)
        # the same URI refuses writes
        con = sqlite3.connect(f"file:{(self.sdir / 'journal.sqlite').as_posix()}?mode=ro", uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("INSERT INTO checks VALUES (9, 'confirmed', 0, 0)")
        con.close()

    def test_receipts_mapped_to_logic_input(self):
        self.info()
        prog = [i for i in self.st["catalog"]["items"] if i["classification"] == "progression"][0]
        rmap = T._receipt_map(self.st, ())
        self.assertIn(int(prog["ap_code"]), set(rmap.values()))
        jid = next(j for j, a in rmap.items() if a == int(prog["ap_code"]))
        make_journal(self.sdir / "journal.sqlite", receipts=[(1, jid), (2, 4242424242), (1 << 40, jid)])
        seen = []

        def logic(info, received):
            seen.append(list(received))
            return {"ok": True, "reachable": [], "needs": {}}
        r = T.build(ROOT, PID, logic=logic)
        self.assertEqual(seen, [[int(prog["ap_code"])]])
        self.assertEqual(r["received"]["count"], 1)
        self.assertEqual(r["received"]["unmapped"], 1)
        self.assertEqual(r["received"]["progression"], {prog.get("ap_name") or prog["name"]: 1})

    def test_logic_result_cached_only_when_ok(self):
        self.info()
        n = []

        def fake_compute(info, received):
            n.append(1)
            if len(n) == 1:
                raise RuntimeError("transient")
            return {"ok": True, "reachable": [], "needs": {}}
        fake = type(sys)("tracker_logic")
        fake.compute = fake_compute
        with mock.patch.dict(sys.modules, {"tracker_logic": fake}):
            T.build(ROOT, PID)
            T.build(ROOT, PID)  # the failure must not stick
            T.build(ROOT, PID)  # the ok result is cached
        self.assertEqual(len(n), 2)

    def test_shelter_checks_name_their_sector(self):
        stamp = next((l for l in self.st["catalog"]["locations"] if l.get("type") in T.SHELTER_TYPES
                      and l["region"] not in ("cabin_or_story", "Menu") and l["region"] in T.REGION_SECTOR), None)
        if stamp is None:
            self.skipTest("no sector-bound shelter-type check in the catalog")
        self.info(ids=[int(stamp["ap_code"])])
        r = T.build(ROOT, PID, logic=False)
        self.assertEqual(r["sectors"][0]["key"], "shelter")
        self.assertIn("unlocks_in", r["sectors"][0]["areas"][0]["checks"][0])

    def test_rem_handins_follow_logic_suppress(self):
        rows = [l for l in self.st["catalog"]["locations"] if l.get("type") == "shelter_event" and "REM Gift Hand-in" in l["name"]
                and l.get("logic_suppress")]
        self.assertEqual(len(rows), 15)  # every hand-in but 01 (Globe, story item, stays vanilla)
        self.info(ids=[int(l["ap_code"]) for l in rows], vanilla_rewards="suppress")
        r = T.build(ROOT, PID, logic=False)
        checks = [c for s in r["sectors"] for a in s["areas"] for c in a["checks"]]
        self.assertEqual(len(checks), 15)
        self.assertTrue(all("unlocks_in" not in c for c in checks))
        # keep: the vanilla pickup region applies
        self.info(ids=[int(l["ap_code"]) for l in rows], vanilla_rewards="keep")
        T._LOGIC_CACHE.clear()
        r = T.build(ROOT, PID, logic=False)
        checks = [c for s in r["sectors"] for a in s["areas"] for c in a["checks"]]
        self.assertTrue(all("unlocks_in" in c for c in checks))
        globe = next(l for l in self.st["catalog"]["locations"] if "REM Gift Hand-in 01" in l["name"])
        self.assertIsNone(globe.get("logic_suppress"))


class HelperTests(Base):
    def test_scene_id(self):
        loc = {"source": {"scene": "natives/stm/environment/scene/stage/st40/st40_301/st40_301_prop_edit_level.scn.21"}}
        self.assertEqual(T._scene_id(loc), "st40_301")
        self.assertIsNone(T._scene_id({"source": {"scene": "x/y"}}))
        self.assertIsNone(T._scene_id({}))
        self.assertIsNone(T._scene_id({"source": None}))

    def test_short(self):
        self.assertEqual(T._short("Warehouse: Box", "Warehouse"), "Box")
        self.assertEqual(T._short("Other: Box", "Warehouse"), "Other: Box")

    def test_session_dir(self):
        self.assertEqual(REAL_SESSION_DIR("/r", "a-b"), Path("/r/runtime/v3-sessions/a-b"))

    def test_every_catalog_location_gets_a_sector_and_area(self):
        for loc in self.st["catalog"]["locations"]:
            sector, area = T._area_of(self.st, loc)
            self.assertIn(sector, T.SECTOR_ORDER)
            self.assertTrue(area)


if __name__ == "__main__":
    unittest.main()
