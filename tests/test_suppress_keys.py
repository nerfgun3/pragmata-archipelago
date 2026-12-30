"""--suppress-keys writer + reward_suppress detection fallback in tools/live_session.py
(synthetic catalog, temp Journal).

    .venv/Scripts/python.exe -I tests/test_suppress_keys.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge import AP_GAME  # noqa: E402
from bridge.catalog import load_catalog, validate_slot_data  # noqa: E402
from bridge.journal import Identity, Journal  # noqa: E402
from bridge.native_session_grant import WEAPON_AP_BASE  # noqa: E402
from live_runner.session import RunnerSession  # noqa: E402

SEED, SLOT = "sk-seed", "Player1"
SP = "8d312dc0-8375-4414-b863-f6bcf8c89354"
G = "adbc6dfc-3583-466d-85ec-9be039bc0cb5"
PROP_G = "504659ee-5af9-4533-a259-f32ca892af9a"
PROP_SPAWN = "0bb681bb-e1dc-4d8d-85cf-693525bdbd84"
CRAYON_G = "e5876f56-33df-474a-8430-b616f17ba218"
CRAYON_POS = [34.06040573120117, 0.09524655342102051, 32.09541702270508]   # draft world_position of CRAYON_G
A_CONT, A_PICK, A_BOX, A_PROP, A_SIM1, A_SIM2, A_REM, A_OUT, A_CRAY = (
    120000000001, 130000000001, 110000000001, 150000000001, 460000000001, 460000000002, 500000000001, 120000000099,
    120000000002)
KEY_ITEM, OTHER_ITEM, BUNDLE = 253027097968, 170000000001, 210330180144
NODE_MH, NODE_DEC, NODE_FAMILY = 231265980841, 231265980842, 2943986455       # Multihack / Decode node items
PERK_MH, PERK_DEC = 3889127890, 1585667794
A_NODE_MH, A_NODE_DEC = 120000000011, 120000000012      # per-pickup rows (not in the slot: default-off)
A_ACQ_MH, A_ACQ_DEC = 120000000021, 120000000022        # per-type 'Hacking Node Acquired' rows


def loc(ap, typ, src):
    return {"ap_code": ap, "name": "L%d" % ap, "type": typ, "region": "r", "vanilla_reward": None,
            "detectable_now": True, "default_enabled": True,
            "detection": {"method": "acquisition_hook", "implemented": True}, "source": src}


def catalog_raw():
    return {"schema": "pragmata.catalog/3",
            "items": [{"ap_code": KEY_ITEM, "name": "Red Gate Key", "family_type": "key_item", "classification": "progression",
                       "native": {"item_hash": 2429803748, "inventory_resource": None, "quantity": 1},
                       "delivery": {"proven": False, "legacy_v2_ap_code": None}},
                      {"ap_code": OTHER_ITEM, "name": "Weapon", "family_type": "weapon", "classification": "useful",
                       "native": {"item_hash": 5, "inventory_resource": None, "quantity": 1},
                       "delivery": {"proven": False, "legacy_v2_ap_code": None}},
                      # real catalog shape: Lunafilament x100 has no item_hash, only source_item_hashes
                      {"ap_code": BUNDLE, "name": "Lunafilament x100", "family_type": "resource_bundle",
                       "classification": "filler",
                       "native": {"item_hash": None, "source_item_hashes": [179699175, 1852445624],
                                  "inventory_resource": 2227368435, "quantity": 100},
                       "delivery": {"proven": False, "legacy_v2_ap_code": None}},
                      {"ap_code": NODE_MH, "name": "Hacking Node: Multihack", "family_type": "hacking_node",
                       "classification": "useful",
                       "native": {"item_hash": NODE_FAMILY, "perk_selector_id": PERK_MH, "inventory_resource": None,
                                  "quantity": 1},
                       "delivery": {"proven": False, "legacy_v2_ap_code": None}},
                      {"ap_code": NODE_DEC, "name": "Hacking Node: Decode", "family_type": "hacking_node",
                       "classification": "useful",
                       "native": {"item_hash": NODE_FAMILY, "perk_selector_id": PERK_DEC, "inventory_resource": None,
                                  "quantity": 1},
                       "delivery": {"proven": False, "legacy_v2_ap_code": None}}],
            "locations": [
                dict(loc(A_ACQ_MH, "hacking_node_acquire", {"guid": None, "unit_hash": PERK_MH})),
                dict(loc(A_ACQ_DEC, "hacking_node_acquire", {"guid": None, "unit_hash": PERK_DEC})),
                dict(loc(A_NODE_MH, "container", {"guid": "aaaaaaaa-0000-4000-8000-000000000001", "spawn_id": None}),
                     vanilla_reward=NODE_MH),
                dict(loc(A_NODE_DEC, "container", {"guid": "aaaaaaaa-0000-4000-8000-000000000002", "spawn_id": None}),
                     vanilla_reward=NODE_DEC),
                loc(A_CONT, "container", {"guid": "4D02D8F6-7169-4B6B-93D7-169833F3E1B9", "spawn_id": SP.upper()}),
                loc(A_PICK, "pickup", {"guid": "c75aee10-ad8e-410b-899a-2a9f80c828e5", "spawn_id": None}),
                dict(loc(A_BOX, "box", {"guid": G.upper(), "spawn_id": None}), vanilla_reward=BUNDLE),
                loc(A_PROP, "stage_item_prop", {"guid": PROP_G, "spawn_id": PROP_SPAWN.upper()}),
                dict(loc(A_CRAY, "container", {"guid": CRAYON_G, "spawn_id": "6330f90b-cfd9-431e-843b-3a404ba2f420"}),
                     vanilla_reward=OTHER_ITEM,
                     detection={"method": "stage_item_got_state", "implemented": True,
                                  "stage_item_key": {"guid": "6330f90b-cfd9-431e-843b-3a404ba2f420",
                                                     "stage_id": 2457266271, "item_id": 2716541145}}),
                loc(A_SIM1, "training_sim", {"guid": None, "mission_id": 165874163}),
                loc(A_SIM2, "training_sim", {"guid": None, "mission_id": 165874164}),
                loc(A_REM, "shelter_event", {"guid": None, "unit_hash": 1650242729, "tags": ["shelter", "rem_gift"]}),
                loc(A_OUT, "container", {"guid": "00000000-1111-4000-8000-000000000001", "spawn_id": None}),
            ],
            "item_pool_modes": {"vanilla_shuffle": {"filler_item": None}}}


class Base(unittest.TestCase):
    mode = "suppress"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        path = self.root / "catalog.json"
        path.write_text(json.dumps(catalog_raw()), encoding="utf-8")
        self.catalog = load_catalog(str(path))
        self.journal = Journal(str(self.root / "j.sqlite"))
        self.journal.bind_identity(Identity(schema_version=1, game=AP_GAME, seed=SEED, team=0, slot=SLOT, save_attestation=None))
        run = self.root / "run"
        run.mkdir()
        self.sess = RunnerSession(journal=self.journal, catalog=self.catalog, table=None, masks={}, state_unit_bindings={},
                                   seed=SEED, slot_name=SLOT, run_dir=run)
        self.mk = self.root / "data" / "pragmata_ap" / "suppress_keys.json"

    def tearDown(self):
        self.sess._log.close()
        self.journal.close()
        self.tmp.cleanup()

    def slot(self, mode, extra_opts=None):
        opts = {"location_set": "all", "item_pool_mode": "vanilla_shuffle"}
        if mode is not None:
            opts["vanilla_rewards"] = mode
        return validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1, "world_version": "t",
            "auto_client_goal": False, "is_research": True, "options": opts,
            "location_ids": sorted([A_CONT, A_PICK, A_BOX, A_PROP, A_SIM1, A_SIM2, A_REM, A_CRAY]),
            "item_ids_in_pool": sorted([KEY_ITEM, OTHER_ITEM])}, self.catalog)

    def attach(self, mode="suppress", flag=True, nodes=False):
        s = self.sess
        s.table = types.SimpleNamespace(locations=[types.SimpleNamespace(ap_id=A_CONT, position=(1.0, 2.0, 3.0)),
                                                   types.SimpleNamespace(ap_id=A_PICK, position=(4.0, 5.0, 6.0)),
                                                   types.SimpleNamespace(ap_id=A_BOX, position=(28.25, -10.5, 101.75))])
        s.slot = self.slot(mode)
        s.draft_positions = {CRAYON_G: list(CRAYON_POS),
                             "aaaaaaaa-0000-4000-8000-000000000001": [7.0, 8.0, 9.0],
                             "aaaaaaaa-0000-4000-8000-000000000002": [1.5, 2.5, 3.5]}
        if nodes:
            s.slot = validate_slot_data({
                "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
                "world_version": "t", "auto_client_goal": False, "is_research": True,
                "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
                "location_ids": sorted(s.slot.location_ids | {A_ACQ_MH, A_ACQ_DEC}),
                "item_ids_in_pool": sorted(s.slot.item_ids_in_pool)}, self.catalog)
        if flag:
            s.suppress_keys_root = str(self.root / "data")
        s.write_suppress_keys()
        return s

    def doc(self):
        d = json.loads(self.mk.read_text(encoding="utf-8"))
        self.assertAlmostEqual(d.pop("written_at"), time.time(), delta=30)
        return d


class Writer(Base):
    def test_no_flag_no_file(self):
        self.attach(flag=False)
        self.assertFalse((self.root / "data").exists())
        self.assertEqual(self.sess.counters["suppress_keys_written"], 0)

    def test_suppress_schema_and_slot_only(self):
        self.attach()
        self.assertEqual(self.doc(), {
            "schema": "pragmata.suppress_keys/1", "vanilla_rewards": "suppress", "slot": SLOT, "seed": SEED,
            "containers": [{"ap": A_CONT, "spawn_id": SP, "pos": [1.0, 2.0, 3.0]},
                           {"ap": A_CRAY, "spawn_id": "6330f90b-cfd9-431e-843b-3a404ba2f420", "pos": CRAYON_POS,
                            "item_ids": [5]},
                           {"ap": A_PICK, "spawn_id": None, "pos": [4.0, 5.0, 6.0]}],
            "boxes": [{"ap": A_BOX, "guid": G, "pos": [28.25, -10.5, 101.75], "item_ids": [179699175, 1852445624]}], "props": [{"ap": A_PROP, "guid": PROP_SPAWN}],
            "sims": [{"ap": A_SIM1, "mission_id": 165874163}, {"ap": A_SIM2, "mission_id": 165874164}],
            "rem_gifts": [{"ap": A_REM, "rem_id": 1650242729}], "shuffled_item_ids": [5, 2429803748], "rem_all_in_slot": True,
            "vanilla_perk_ids": [], "story_ability_block_ids": [], "overdrive_story_block": False,
            "primary_weapon_block": False})
        self.assertNotIn(A_OUT, [c["ap"] for c in self.doc()["containers"]])
        self.assertFalse(self.mk.with_name("suppress_keys.json.tmp").exists())

    def test_node_pickups_keyed_to_per_type_ap_decode_included_and_owned_perks(self):
        s = self.attach(nodes=True)
        d = self.doc()
        by = {c["ap"]: c for c in d["containers"]}
        self.assertEqual(by[A_ACQ_MH], {"ap": A_ACQ_MH, "spawn_id": None, "pos": [7.0, 8.0, 9.0],
                                        "item_ids": [NODE_FAMILY], "perk_id": PERK_MH})
        self.assertEqual(by[A_ACQ_DEC], {"ap": A_ACQ_DEC, "spawn_id": None, "pos": [1.5, 2.5, 3.5],
                                         "item_ids": [NODE_FAMILY], "perk_id": PERK_DEC})   # Decode keyed now
        self.assertNotIn(A_NODE_MH, by)                        # per-pickup rows are never the ap
        self.assertTrue(all("perk_id" not in c for c in d["containers"] if c["ap"] not in (A_ACQ_MH, A_ACQ_DEC)))
        self.assertEqual(d["vanilla_perk_ids"], [])            # no forced Decode; owned set unknown -> none
        blk = {"schema": "pragmata.enhance_levels/1", "known": True, "version": 1, "read_sequence": 5, "reads": 5,
               "error_count": 0, "last_error": None, "perks_total": 2,
               "perks": [{"perk_id": 99, "level": 0, "unlocked": True}, {"perk_id": PERK_MH, "level": 0, "unlocked": False}]}
        snap = types.SimpleNamespace(raw={"enhance_levels": blk}, sequence=5)
        s._track_owned_perks(snap)
        s.write_suppress_keys()
        self.assertEqual(self.doc()["vanilla_perk_ids"], [99])
        snap.sequence = 6                                      # stale block (read_sequence != poll sequence)
        s._track_owned_perks(snap)
        s.write_suppress_keys()
        self.assertEqual(self.doc()["vanilla_perk_ids"], [99])  # a stale block keeps the last fresh set
        snap.raw = {}                                          # block absent/unreadable: still kept
        s._track_owned_perks(snap)
        self.assertEqual(sorted(s._owned_perks), [99])
        # AP just delivered a perk: unioned until a block shows it
        s._ap_perks_pending[PERK_MH] = s._wg_clock()
        s._track_owned_perks(snap)
        self.assertEqual(sorted(s._owned_perks), sorted([99, PERK_MH]))
        snap.raw, snap.sequence = {"enhance_levels": dict(blk, perks=[{"perk_id": 99, "level": 0, "unlocked": False}])}, 5
        snap.raw["enhance_levels"]["perks_total"] = 1
        s._ap_perks_pending.clear()
        s._track_owned_perks(snap)                             # fresh positive block replaces (rollback may shrink)
        s.write_suppress_keys()
        self.assertEqual(self.doc()["vanilla_perk_ids"], [])
        snap.boot_id = "OTHER"                                 # another boot: nothing carries over from a stale block
        snap.sequence = 9
        s._owned_perks = frozenset({7})
        s._owned_perks_boot = "B0"
        s._track_owned_perks(snap)
        self.assertIsNone(s._owned_perks)

    def test_node_pickups_unkeyed_when_per_type_row_not_in_slot(self):
        s = self.attach()                                      # per-type rows not in this slot
        self.assertFalse([c for c in self.doc()["containers"] if c.get("perk_id")])

    def test_keep_and_absent_are_neutral(self):
        for mode, shown in (("keep", "keep"), (None, "absent")):
            self.sess._suppress_keys_last = None
            self.attach(mode=mode)
            d = self.doc()
            self.assertEqual(d["vanilla_rewards"], shown)
            self.assertEqual([d[k] for k in ("containers", "boxes", "props", "sims", "rem_gifts", "shuffled_item_ids")], [[]] * 6)
            self.assertEqual((d["slot"], d["seed"]), (SLOT, SEED))

    def test_shuffled_ids_are_every_pool_item_hash(self):
        self.attach()
        raw = catalog_raw()
        want = sorted({it["native"]["item_hash"] for it in raw["items"]
                       if it["ap_code"] in (KEY_ITEM, OTHER_ITEM) and type((it.get("native") or {}).get("item_hash")) is int})
        self.assertEqual(self.doc()["shuffled_item_ids"], want)
        self.assertGreaterEqual(len(want), 1)

    def test_written_at_refresh_and_neutral_shutdown(self):
        s = self.attach()
        first = json.loads(self.mk.read_text(encoding="utf-8"))["written_at"]
        s._suppress_keys_t -= 61
        s.write_suppress_keys()
        self.assertEqual(s.counters["suppress_keys_written"], 2)
        s.write_suppress_keys(neutral=True)
        d = json.loads(self.mk.read_text(encoding="utf-8"))
        self.assertEqual((d["vanilla_rewards"], d["containers"], d["shuffled_item_ids"]), ("absent", [], []))
        self.assertGreaterEqual(d["written_at"], first)

    def test_stale_suppress_file_overwritten_by_neutral(self):
        self.attach("suppress")
        self.assertTrue(self.doc()["containers"])
        self.sess.slot = self.slot("keep")
        self.sess.write_suppress_keys()
        self.assertEqual(self.doc()["containers"], [])

    def test_sims_pending_only_rewrite_and_no_rewrite_when_unchanged(self):
        s = self.attach()
        s.write_suppress_keys()
        self.assertEqual(s.counters["suppress_keys_written"], 1)
        mtime = self.mk.stat().st_mtime_ns
        s.write_suppress_keys()
        self.assertEqual((s.counters["suppress_keys_written"], self.mk.stat().st_mtime_ns), (1, mtime))
        self.journal.mark_check_pending(A_SIM1)
        s.write_suppress_keys()
        self.assertEqual(s.counters["suppress_keys_written"], 2)
        self.assertEqual([r["ap"] for r in self.doc()["sims"]], [A_SIM2])

    def test_write_failure_counted(self):
        s = self.attach(flag=False)
        blocker = self.root / "blocked"
        blocker.write_text("x")
        s.suppress_keys_root = str(blocker)             # a file where the directory must go
        s.write_suppress_keys()
        self.assertEqual((s.counters["suppress_keys_failed"], s.counters["suppress_keys_written"]), (1, 0))
        s.write_node_markers()
        self.assertEqual((s.counters["node_markers_failed"], s.counters["node_markers_written"]), (1, 0))

    # node_markers.json (reward_gate.lua node AP markers): keyed node perks whose per-type row is still unchecked
    def test_node_markers_pending_per_type_rows_only(self):
        s = self.attach(nodes=True)
        nm = self.mk.with_name("node_markers.json")
        s.write_node_markers()
        self.assertEqual(json.loads(nm.read_text(encoding="utf-8")),
                         {"schema": "pragmata.node_markers/1", "pending_node_perk_ids": sorted([PERK_MH, PERK_DEC])})
        s.write_node_markers()
        self.assertEqual(s.counters["node_markers_written"], 1)            # unchanged: not rewritten
        self.journal.mark_check_pending(A_ACQ_MH)                   # Multihack's per-type check taken
        s.write_node_markers()
        self.assertEqual(json.loads(nm.read_text(encoding="utf-8"))["pending_node_perk_ids"], [PERK_DEC])
        self.assertEqual(s.counters["node_markers_written"], 2)
        self.assertFalse(nm.with_name("node_markers.json.tmp").exists())

    def test_node_markers_empty_without_node_rows_or_suppress_none_without_flag(self):
        s = self.attach()                                           # per-type rows not in this slot
        nm = self.mk.with_name("node_markers.json")
        s.write_node_markers()
        self.assertEqual(json.loads(nm.read_text(encoding="utf-8"))["pending_node_perk_ids"], [])
        s.slot = self.slot("keep")
        self.assertEqual(s.pending_node_perk_ids(), [])
        nm.unlink()
        self.sess._node_markers_last = None
        s.suppress_keys_root = None
        s.write_node_markers()
        self.assertFalse(nm.exists())


class Fallback(Base):
    def raw(self, events, seqs_boot="b1"):
        return {"reward_suppress": {"schema": "pragmata.reward_suppress/1", "events": events}}

    def ev(self, seq, ap=A_CONT, **kw):
        e = {"seq": seq, "t": 1.0, "kind": "container", "key": "k", "ap": ap, "match": "spawn_id", "item_id": 1, "qty": 1,
             "skipped": True, "log_only": False, "reason": "suppressed"}
        e.update(kw)
        return e

    def test_baseline_dedupe_and_filters(self):
        s = self.attach()
        snap = types.SimpleNamespace(boot_id="b1", sequence=1)
        # first read of the boot: settled, never replayed
        s._observe_reward_suppress(self.raw([self.ev(0)]), snap)
        self.assertEqual((self.journal.pending_checks(), s.counters["rs_baseline_settled"]), ([], 1))
        evs = [self.ev(0), self.ev(1, ap=A_BOX, kind="box"), self.ev(2, skipped=False), self.ev(3, log_only=True),
               self.ev(4, ap=None, kind="candidate"), self.ev(5, ap=A_OUT), self.ev(6, ap=A_PROP, kind="prop")]
        s._observe_reward_suppress(self.raw(evs), snap)
        self.assertEqual(self.journal.pending_checks(), [A_BOX, A_PROP])
        self.assertEqual((s.counters["rs_accept_new"], s.counters["rs_not_slot"]), (2, 1))
        s._observe_reward_suppress(self.raw(evs), snap)                    # same ring again: nothing new
        self.assertEqual((s.counters["rs_accept_new"], s.counters["rs_events"]), (2, 6))
        s._observe_reward_suppress(self.raw(evs + [self.ev(7, ap=A_BOX, kind="box")]), snap)   # already checked
        self.assertEqual((s.counters["rs_accept_new"], s.counters["rs_already_checked"]), (2, 1))
        self.assertEqual(self.journal.accepted_event_count(), 2)

    def test_node_skip_sends_per_type_check_once_and_one_placeholder(self):
        s = self.attach(nodes=True)
        s.rack_placeholder_qty = 100
        snap = types.SimpleNamespace(boot_id="b1", sequence=1)
        s._observe_reward_suppress(self.raw([]), snap)
        node = dict(ap=A_ACQ_MH, perk_id=PERK_MH, item_id=NODE_FAMILY)
        # two skipped pickups, one type
        s._observe_reward_suppress(self.raw([self.ev(0, **node), self.ev(1, **node)]), snap)
        self.assertEqual(self.journal.pending_checks(), [A_ACQ_MH])
        recs = [r for r in self.journal.iter_receipts() if r.location_id == A_ACQ_MH]
        self.assertEqual(len(recs), 1)
        self.assertEqual((s.counters["wr_placeholder_new"], s.counters["wr_placeholder_dup"]), (1, 1))
        # restart: new in-memory floor (same journal) replays the ring -> no second receipt
        s._rs_floor.clear()
        s._observe_reward_suppress(self.raw([]), snap)
        s._observe_reward_suppress(self.raw([self.ev(5, **node)]), snap)
        self.assertEqual(len([r for r in self.journal.iter_receipts() if r.location_id == A_ACQ_MH]), 1)
        # a type already checked (perk delivery auto-send) still sends nothing new
        self.assertEqual(self.journal.pending_checks(), [A_ACQ_MH])
        # placeholder off by default: owned/unsuppressed paths never grant
        s.rack_placeholder_qty = 0
        s._observe_reward_suppress(self.raw([self.ev(6, ap=A_ACQ_DEC, perk_id=PERK_DEC, item_id=NODE_FAMILY)]), snap)
        self.assertEqual(len([r for r in self.journal.iter_receipts() if r.location_id == A_ACQ_DEC]), 0)

    def test_second_boot_is_baselined(self):
        s = self.attach()
        s._observe_reward_suppress(self.raw([]), types.SimpleNamespace(boot_id="b1", sequence=1))
        s._observe_reward_suppress(self.raw([self.ev(0)]), types.SimpleNamespace(boot_id="b2", sequence=1))
        self.assertEqual(self.journal.pending_checks(), [])

    def test_sim_events_logged_not_sent(self):
        s = self.attach()
        snap = types.SimpleNamespace(boot_id="b1", sequence=1)
        s._observe_reward_suppress(self.raw([]), snap)
        s._observe_reward_suppress(self.raw([self.ev(0)]), snap, in_sim=True)
        self.assertEqual((self.journal.pending_checks(), s.counters["rs_events"], s.counters["rs_sim_ignored"]), ([], 1, 1))
        s._observe_reward_suppress(self.raw([self.ev(0)]), snap)           # settled: not replayed after the sim
        self.assertEqual(self.journal.pending_checks(), [])

    def test_bad_block_counted(self):
        s = self.attach()
        s._observe_reward_suppress({"reward_suppress": {"schema": "x", "events": []}}, types.SimpleNamespace(boot_id="b", sequence=1))
        self.assertEqual(s.counters["rs_block_invalid"], 1)


ABIL, PERK_CS = 261498176469, 1379549660                 # Ability: Critical Shot (native perk_id)


class PoolPerks(Base):
    """pool_perk_ids (printer_gate.lua): perk ids of the slot's POOLED ability / hacking-node items; absent when none."""

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_ability():
            raw = orig()
            raw["items"].append({"ap_code": ABIL, "name": "Ability: Critical Shot", "family_type": "ability",
                                 "classification": "useful",
                                 "native": {"item_hash": PERK_CS, "perk_id": PERK_CS, "inventory_resource": None,
                                            "quantity": None},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            return raw
        globals()["catalog_raw"] = with_ability
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def pooled(self, pool, mode="suppress"):
        s = self.attach(mode=mode)
        s.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "t", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
            "location_ids": sorted(s.slot.location_ids), "item_ids_in_pool": sorted(pool)}, self.catalog)
        s._supp_static, s._suppress_keys_last = None, None
        s.write_suppress_keys()
        return self.doc()

    def test_pooled_ability_and_node_perks_only(self):
        d = self.pooled([KEY_ITEM, OTHER_ITEM, NODE_MH, ABIL])
        # Decode node not pooled; key item / weapon no
        self.assertEqual(d["pool_perk_ids"], sorted([PERK_MH, PERK_CS]))
        self.assertNotIn(NODE_FAMILY, d["pool_perk_ids"])

    def test_absent_without_pooled_perks_or_outside_suppress(self):
        self.assertNotIn("pool_perk_ids", self.pooled([KEY_ITEM, OTHER_ITEM]))
        self.assertNotIn("pool_perk_ids", self.pooled([NODE_MH, ABIL], mode="keep"))


MOD_OW, MOD_SD, PERK_OW, PERK_SD = 263203929731, 263141323042, 203929731, 3141323042   # Overclocked W. / Self-defense


class PoolModPerks(Base):
    """pool_mod_perk_ids (stamp_gate.lua): perk_selector_id of the slot's POOLED mod items; absent when none."""
    pooled = PoolPerks.pooled

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_mods():
            raw = orig()
            for ap, name, perk in ((MOD_OW, "Mod: Overclocked Weaponry", PERK_OW),
                                   (MOD_SD, "Mod: Self-defense Response", PERK_SD)):
                raw["items"].append({"ap_code": ap, "name": name, "family_type": "mod", "classification": "useful",
                                     "native": {"item_hash": 629542793, "perk_selector_id": perk,
                                                "inventory_resource": None, "quantity": 1},
                                     "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            return raw
        globals()["catalog_raw"] = with_mods
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def test_pooled_mod_perks_only(self):
        d = self.pooled([KEY_ITEM, NODE_MH, MOD_OW])
        self.assertEqual(d["pool_mod_perk_ids"], [PERK_OW])                 # Self-defense not pooled
        self.assertEqual(d["pool_perk_ids"], [PERK_MH])                      # mods never enter pool_perk_ids
        self.assertIn(629542793, d["shuffled_item_ids"])                     # family hash only (the gate ignores it)

    def test_mod_field_absent_without_pooled_mods_or_outside_suppress(self):
        self.assertNotIn("pool_mod_perk_ids", self.pooled([KEY_ITEM, NODE_MH]))
        self.assertNotIn("pool_mod_perk_ids", self.pooled([MOD_OW, MOD_SD], mode="keep"))


A_ST_IN, A_ST_OUT, A_BINGO = 540000000001, 540000000002, 550000000001
SHOP_B0C7, SHOP_B0C2, SHOP_B0_TRIPLE = 3307769399, 2041117096, 1154240407


class StampShopIds(Base):
    """stamp_shop_ids (stamp_gate.lua): unit hashes (= shop ids) of the slot's stamp_cell / stamp_bingo rows only;
    absent when the catalog has no stamp rows (the exact-doc test above), [] when none is in the slot."""

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_stamps():
            raw = orig()
            for ap, typ, h in ((A_ST_IN, "stamp_cell", SHOP_B0C7), (A_ST_OUT, "stamp_cell", SHOP_B0C2),
                               (A_BINGO, "stamp_bingo", SHOP_B0_TRIPLE)):
                raw["locations"].append(dict(loc(ap, typ, {"guid": None, "unit_hash": h}),
                                             detection={"method": "state_unit_bit", "implemented": True,
                                                        "unit_hash": h, "mask": 1}))
            return raw
        globals()["catalog_raw"] = with_stamps
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def with_locations(self, extra, mode="suppress"):
        s = self.attach(mode=mode)
        s.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "t", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
            "location_ids": sorted(s.slot.location_ids | set(extra)),
            "item_ids_in_pool": sorted(s.slot.item_ids_in_pool)}, self.catalog)
        s._supp_static, s._suppress_keys_last = None, None
        s.write_suppress_keys()
        return self.doc()

    def test_slot_stamp_rows_only(self):
        self.assertEqual(self.with_locations([A_ST_IN, A_BINGO])["stamp_shop_ids"], sorted([SHOP_B0C7, SHOP_B0_TRIPLE]))
        self.assertEqual(self.with_locations([])["stamp_shop_ids"], [])
        self.assertNotIn("stamp_shop_ids", self.with_locations([A_ST_IN], mode="keep"))


GLOBE, GLOBE_ITEM, A_SREM = 1449550544, 293575129763, 533602345359


class PropSkipReleasesEcho(Base):
    """A suppressed world pickup (a skipped, not log-only prop event with an AP code of this slot) sends its check and
    releases the delivery echo that an AP delivery of the same key item left behind."""

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_globe():
            raw = orig()
            raw["items"].append({"ap_code": GLOBE_ITEM, "name": "Earth Memory: Globe", "family_type": "other",
                                 "classification": "useful",
                                 "native": {"item_hash": GLOBE, "inventory_resource": None, "quantity": 1},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            raw["locations"].append(dict(loc(A_SREM, "story_rem_pickup", {"guid": None, "unit_hash": GLOBE,
                                                                          "rem_hash": GLOBE, "tags": ["story_rem"]}),
                                         vanilla_reward=GLOBE_ITEM,
                                         detection={"method": "state_unit_bit", "implemented": True,
                                                    "unit_hash": GLOBE, "mask": 128}))
            return raw
        globals()["catalog_raw"] = with_globe
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def keyed(self, locs, pool, mode="suppress"):
        s = self.attach(mode=mode)
        s.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "t", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
            "location_ids": sorted(s.slot.location_ids | set(locs)), "item_ids_in_pool": sorted(pool)}, self.catalog)
        s._supp_static, s._suppress_keys_last = None, None
        s.write_suppress_keys()
        return self.doc()

    def test_skip_event_sends_the_check_and_releases_its_delivery_echo(self):
        s = self.attach()
        self.keyed([A_SREM], [KEY_ITEM, GLOBE_ITEM])
        exp = s._echo.expect(GLOBE, kind="inventory_key_item", mask=0x80, location_ids=[A_SREM], delivery_ref="receipt=1")
        s._echo.settle(exp, confirmed=True)
        self.journal.mark_check_pending(A_SREM)                              # AP Globe delivery set 0x80 -> state unit
        self.assertEqual(s.sendable(), [])                                   # ... quarantined as a delivery echo
        snap = types.SimpleNamespace(boot_id="b1", sequence=1)
        s._observe_reward_suppress({"reward_suppress": {"schema": "pragmata.reward_suppress/1", "events": []}}, snap)
        ev = {"seq": 0, "t": 1.0, "kind": "prop", "key": "item:%d" % GLOBE, "ap": A_SREM, "match": "item_id",
              "item_id": GLOBE, "qty": 1, "skipped": True, "log_only": False, "reason": "keyed"}
        s._observe_reward_suppress({"reward_suppress": {"schema": "pragmata.reward_suppress/1", "events": [ev]}}, snap)
        self.assertEqual(s.sendable(), [A_SREM])                             # the real (suppressed) pickup releases it
        self.assertEqual(s.counters["echo_world_released"], 1)


A_KCASE, KCASE_G, KCASE_SPAWN = 151864461854, "4335b8a6-90db-4145-a467-28dc14cd9b23", "ecf02a12-6e6d-0b4b-14d4-e6f53d2885d9"
A_HOLDER, HOLDER_G, HOLDER_SPAWN, CARTRIDGE = (152833815385, "c8f178c2-37b8-4b17-a027-487acc57e71d",
                                               "6734ea76-c90e-0119-1094-8653e5b2f9e7", 291592818406)
A_TD, TD_G, TD_SPAWN = (112243205016, "91ee7b9d-80ae-4139-b4ad-e6ac1d1165c3", "b205e233-b65c-4390-8597-80f98e33dee1")
A_XP, XP_G, XP_SPAWN, EXPANDER = (152062358049, "048bb87d-f983-4bd2-a489-823bc6f58c57",
                                  "ab4e2ac9-0735-01dc-143a-4c12ef1092ad", 292392658014)
XP_POS = [-2.4822187423706055, 0.009947538375854492, 21.68484115600586]     # draft world_position of XP_G


class KeyCaseProps(Base):
    """World Red Gate Key cases / Cartridge Holder props: a stage_item_prop row with detection
    reward_gate_prop (or reward_gate_armed true) and a POOLED vanilla reward with an item_hash becomes an ARMED props
    entry (reward_gate.lua PER-ENTRY ARMING) carrying the vanilla item ids; every other prop row keeps {ap, guid}."""

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_case():
            raw = orig()
            raw["items"].append({"ap_code": CARTRIDGE, "name": "Cartridge Holder", "family_type": "other",
                                 "classification": "useful",
                                 "native": {"item_hash": 3940343410, "inventory_resource": None, "quantity": None},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            raw["locations"].append(dict(loc(A_KCASE, "stage_item_prop", {"guid": KCASE_G, "spawn_id": KCASE_SPAWN}),
                                         vanilla_reward=KEY_ITEM,
                                         detection={"method": "reward_gate_prop", "implemented": True}))
            raw["locations"].append(dict(loc(A_HOLDER, "stage_item_prop", {"guid": HOLDER_G, "spawn_id": HOLDER_SPAWN}),
                                         vanilla_reward=CARTRIDGE,
                                         detection={"method": "stage_item_got_state", "implemented": True,
                                                    "reward_gate_armed": True,
                                                    "stage_item_key": {"guid": HOLDER_SPAWN, "stage_id": 4109602405,
                                                                       "item_id": 594562125}}))
            raw["items"].append({"ap_code": EXPANDER, "name": "Storage Expander", "family_type": "other",
                                 "classification": "useful",
                                 "native": {"item_hash": 1931569026, "inventory_resource": None, "quantity": None},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            raw["locations"].append(dict(loc(A_XP, "stage_item_prop", {"guid": XP_G, "spawn_id": XP_SPAWN}),
                                         vanilla_reward=EXPANDER,
                                         detection={"method": "stage_item_got_state", "implemented": True,
                                                    "reward_gate_armed": True,
                                                    "stage_item_key": {"guid": XP_SPAWN, "stage_id": 595728280,
                                                                       "item_id": 1013130784}}))
            raw["items"].append({"ap_code": 292558843129, "name": "Training Data", "family_type": "key_item",
                                 "classification": "progression",
                                 "native": {"item_hash": 1942031930, "inventory_resource": None, "quantity": 1},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            raw["locations"].append(dict(loc(A_TD, "box", {"guid": TD_G, "spawn_id": TD_SPAWN}),
                                         vanilla_reward=292558843129, kind={"prefab": "sm72_053_10"},
                                         detection={"method": "stage_item_got_state", "implemented": True,
                                                    "stage_item_key": {"guid": TD_SPAWN, "stage_id": 2833259719,
                                                                       "item_id": 1942031930}}))
            return raw
        globals()["catalog_raw"] = with_case
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def test_training_data_prop_armed_by_spawn_id_only_when_pooled(self):
        armed = {"ap": A_TD, "guid": TD_SPAWN, "armed": True, "item_ids": [1942031930]}
        self.assertIn(armed, self.props([A_TD], pool=[KEY_ITEM, 292558843129]))
        self.assertNotIn(TD_G, [p["guid"] for p in self.props([A_TD], pool=[KEY_ITEM, 292558843129])])
        self.assertEqual(self.doc()["boxes"], [b for b in self.doc()["boxes"] if b.get("guid") != TD_G])
        self.assertNotIn(armed, self.props([A_TD], pool=[KEY_ITEM]))

    def props(self, locs, mode="suppress", pool=None):
        s = self.attach(mode=mode)
        s.draft_positions[XP_G] = list(XP_POS)
        s.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "t", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
            "location_ids": sorted(s.slot.location_ids | set(locs)),
            "item_ids_in_pool": sorted(s.slot.item_ids_in_pool if pool is None else pool)}, self.catalog)
        s._supp_static, s._suppress_keys_last = None, None
        s.write_suppress_keys()
        return self.doc()["props"]

    def test_case_row_armed_with_vanilla_ids_others_plain(self):
        self.assertEqual(self.props([A_KCASE]), [{"ap": A_PROP, "guid": PROP_SPAWN},
                                                 {"ap": A_KCASE, "guid": KCASE_SPAWN, "armed": True,
                                                  "item_ids": [2429803748]}])
        self.assertEqual(self.props([]), [{"ap": A_PROP, "guid": PROP_SPAWN}])     # row not in the slot
        self.assertEqual(self.props([A_KCASE], mode="keep"), [])                     # neutral outside suppress
        self.assertEqual(self.props([A_KCASE], pool=[OTHER_ITEM])[1], {"ap": A_KCASE, "guid": KCASE_SPAWN})  # unpooled

    def test_capacity_holder_armed_only_when_its_item_is_pooled(self):
        armed = {"ap": A_HOLDER, "guid": HOLDER_SPAWN, "armed": True, "item_ids": [3940343410]}
        self.assertIn(armed, self.props([A_HOLDER], pool=[KEY_ITEM, CARTRIDGE]))
        self.assertIn({"ap": A_HOLDER, "guid": HOLDER_SPAWN}, self.props([A_HOLDER], pool=[KEY_ITEM]))

    def test_storage_expander_entry_has_pos_armed_only_when_pooled(self):
        armed = {"ap": A_XP, "guid": XP_SPAWN, "pos": XP_POS, "armed": True, "item_ids": [1931569026]}
        self.assertIn(armed, self.props([A_XP], pool=[KEY_ITEM, EXPANDER]))
        self.assertIn({"ap": A_XP, "guid": XP_SPAWN, "pos": XP_POS}, self.props([A_XP], pool=[KEY_ITEM]))


PULSE_ITEM, PULSE_ID = 241860925517, 1028629837


def wl_snap(seq, unlocked, boot="b1", read_seq=None, known=True):
    rows = [{"weapon_id": PULSE_ID, "level": 0, "unlocked": unlocked}, {"weapon_id": 775612873, "level": 0, "unlocked": True}]
    blk = {"schema": "pragmata.weapon_levels/1", "known": known, "read_sequence": seq if read_seq is None else read_seq,
           "reads": 1, "error_count": 0, "weapons_total": len(rows) if known else None, "weapons": rows if known else []}
    return types.SimpleNamespace(raw={"weapon_levels": blk}, sequence=seq, boot_id=boot)


class PrimaryWeaponBlock(Base):
    """primary_weapon_block (reward_gate.lua / weapon_pickup_observer.lua): True only while 'Weapon: Pulse Carbine' is
    pooled and the observer's FRESH weapon_levels block does not show it unlocked (unknown -> True, like Overdrive)."""

    def setUp(self):
        orig = globals()["catalog_raw"]

        def with_pulse():
            raw = orig()
            raw["items"].append({"ap_code": PULSE_ITEM, "name": "Weapon: Pulse Carbine", "family_type": "weapon",
                                 "classification": "useful",
                                 "native": {"item_hash": PULSE_ID, "weapon_id": PULSE_ID, "inventory_resource": None,
                                            "quantity": 1},
                                 "delivery": {"proven": False, "legacy_v2_ap_code": None}})
            return raw
        globals()["catalog_raw"] = with_pulse
        try:
            super().setUp()
        finally:
            globals()["catalog_raw"] = orig

    def block(self, pool, mode="suppress"):
        s = self.attach(mode=mode)
        s.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "t", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle", "vanilla_rewards": mode},
            "location_ids": sorted(s.slot.location_ids), "item_ids_in_pool": sorted(pool)}, self.catalog)
        s._supp_static, s._suppress_keys_last = None, None
        s.write_suppress_keys()
        return self.doc().get("primary_weapon_block")

    def test_pooled_unknown_blocks_then_fresh_unlock_releases(self):
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), True)              # pooled, unlock state unknown -> block
        s = self.sess
        s._track_unlocked_weapons(wl_snap(5, False))
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), True)              # fresh: not unlocked
        s._track_unlocked_weapons(wl_snap(6, True))
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), False)             # fresh: unlocked (AP received)
        s._track_unlocked_weapons(wl_snap(7, False, read_seq=6))              # stale block: keeps the last fresh set
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), False)
        s._track_unlocked_weapons(wl_snap(8, False))                           # reload to an older save: block again
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), True)
        s._track_unlocked_weapons(wl_snap(9, True))
        s._track_unlocked_weapons(wl_snap(1, False, boot="b2", known=False))   # new boot, unknown block
        self.assertIs(self.block([KEY_ITEM, PULSE_ITEM]), True)

    def test_not_pooled_false_and_neutral_outside_suppress(self):
        self.assertIs(self.block([KEY_ITEM]), False)                          # not pooled -> vanilla racks + container
        self.assertIsNone(self.block([KEY_ITEM, PULSE_ITEM], mode="keep"))     # neutral form: no key at all


class BlockedPrintWeapons(PrimaryWeaponBlock):
    """blocked_print_weapon_ids (printer_gate.lua field printer hook): native weapon ids of the slot's pooled
    weapon-family items whose AP item has no journal receipt yet; absent when empty or outside suppress."""

    def ids(self, pool, mode="suppress"):
        self.block(pool, mode)
        return self.doc().get("blocked_print_weapon_ids")

    def test_pooled_not_received_then_received_by_ap_code(self):
        self.assertEqual(self.ids([KEY_ITEM, OTHER_ITEM, PULSE_ITEM]), [PULSE_ID])   # OTHER_ITEM: no weapon_id
        self.journal.record_receipt(0, PULSE_ITEM, -1, 0, 0)
        self.assertIsNone(self.ids([KEY_ITEM, PULSE_ITEM]))

    def test_synthetic_weapon_receipt_counts_as_received(self):
        self.journal.record_receipt(0, WEAPON_AP_BASE + PULSE_ID, -1, 0, 0)
        self.assertIsNone(self.ids([KEY_ITEM, PULSE_ITEM]))

    def test_absent_when_not_pooled_or_outside_suppress(self):
        self.assertIsNone(self.ids([KEY_ITEM]))
        self.assertIsNone(self.ids([KEY_ITEM, PULSE_ITEM], mode="keep"))

    test_pooled_unknown_blocks_then_fresh_unlock_releases = None             # same fixture; do not re-run the parent's
    test_not_pooled_false_and_neutral_outside_suppress = None


if __name__ == "__main__":
    unittest.main()
