"""bridge/weapon_pickup_check_source.py + its tools/live_session.py wiring (synthetic
catalog fixture following the detector<->catalog contract; temp Journals only; no game, no AP).

    .venv/Scripts/python.exe -I tests/test_weapon_pickup_check_source.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge import AP_GAME  # noqa: E402
from bridge.catalog import CatalogError, load_catalog, validate_slot_data  # noqa: E402
from bridge.journal import Identity, Journal  # noqa: E402
from bridge.weapon_pickup_check_source import (  # noqa: E402
    ACCEPT, ALREADY_CHECKED, IGNORE, LOG_ONLY, QUARANTINE, UNATTRIBUTED_KIND, WeaponRackCheckSource,
    load_weapon_rack_bindings, rack_bindings_from_catalog_raw)
from bridge.weapon_pickups import METHODS, SCHEMA, parse_weapon_pickups  # noqa: E402
from live_runner.constants import WR_BASE_NAME, WR_SETTLED_NAME  # noqa: E402
from live_runner.session import RunnerSession  # noqa: E402

SEED, SLOT = "wr-seed", "Player1"
SHOCKWAVE, DECOY, LIM, STASIS = 163051433, 1504483110, 4000000001, 4000000002
LOC_SW, LOC_DECOY, LOC_LIM, LOC_STASIS = 130000000001, 130000000002, 130000000003, 130000000004
G1, G2, G3 = ("3f29d755-b8f2-01f1-0081-dee0f4ce8380", "3ec3b256-31f7-41b7-9c71-22f03ed610bd",
              "f1989dc6-9c1d-4a1f-95fa-9da6480db924")
P1, P2 = [-22.373, -15.773, 99.899], [-1.619, -15.688, 102.616]


def _rack(sid, stage, pos, guid="90ec45e1-4644-4bff-b032-10c9dd2b9d7a"):
    return {"spawn_id": sid, "guid": guid, "stage": stage, "position": pos}


def _weapon_row(ap, wid, name, racks, implemented=True):
    return {"ap_code": ap, "name": "Weapon Acquired: " + name, "type": "weapon", "region": "Weapons",
            "vanilla_reward": None, "detectable_now": True, "default_enabled": True,
            "detection": {"method": "state_unit_bit", "implemented": True, "unit_hash": wid, "mask": 128,
                          "world_pickup": {"implemented": implemented, "method": "weapon_rack", "weapon_id": wid,
                                           "racks": racks, "corroboration": "state_unit_bit 0x80",
                                           "basis": "CATALOG", "live_verified": False,
                                           "locations": [], "methods": []}}}


def catalog_raw():
    return {
        "schema": "pragmata.catalog/3",
        "items": [{"ap_code": 170000000001, "name": "Weapon: Shockwave Gun", "family_type": "weapon",
                   "classification": "useful", "native": {"inventory_resource": None, "quantity": 1},
                   "delivery": {"proven": False, "legacy_v2_ap_code": None}}],
        "locations": [
            _weapon_row(LOC_SW, SHOCKWAVE, "Shockwave Gun", [
                _rack(G1.upper(), "st14_105", P1), _rack(G2, "st14_109", P2),
                _rack(G3, "st80_040", [40.5, 13.0, 7.0])]),                    # sim rack: dropped
            _weapon_row(LOC_DECOY, DECOY, "Decoy Generator", [_rack(None, "st20_100", [1, 2, 3])]),
            _weapon_row(LOC_LIM, LIM, "Lim Cannon", [_rack(None, "st72_100", [0, 0, 0])], implemented=False),
            _weapon_row(LOC_STASIS, STASIS, "Stasis Net", [_rack(7, "st72_100", [5, 5, 5])]),  # HC only
        ],
        "item_pool_modes": {"vanilla_shuffle": {"filler_item": None}},
    }


def ev(wseq, **over):
    e = {"wseq": wseq, "kind": "rack_get", "method": METHODS["rack_get"], "weapon_id": SHOCKWAVE,
         "config_trigger_hash": 3321874965, "trigger_hash": 3321874965, "is_get_before": False,
         "is_get_after": True, "position": list(P1), "position_source": "driver_gameobject", "spawn_id": G1,
         "object_type": "app.sm90_112PropDriver", "arg_type": None, "ap_grant_flag": False,
         "game_timestamp": 1000 + wseq, "phase": 20, "is_playable": True, "scene_hashes": [7]}
    e.update(over)
    return e


def log_ev(wseq, kind="pick_drop_item", **over):
    e = ev(wseq, kind=kind, method=METHODS[kind], config_trigger_hash=None, trigger_hash=None,
           is_get_before=None, is_get_after=None, position=None, position_source=None, spawn_id=None,
           object_type="app.InventoryManager")
    e.update(over)
    return e


def block(events, next_wseq=None, boot="boot-1", enabled=True, known=True):
    nxt = next_wseq if next_wseq is not None else (events[-1]["wseq"] + 1 if events else 0)
    known = known and enabled
    return parse_weapon_pickups({
        "schema": SCHEMA, "enabled": enabled, "known": known,
        "state": ("armed" if known else "pending") if enabled else "off", "blocker": None,
        "truncated": False, "boot_id": boot, "next_wseq": nxt, "dropped": 0,
        "hooks": {k: "armed" for k in METHODS}, "position_ready": True, "spawn_id_ready": True,
        "spawn_read_errors": 0, "last_error": None, "events": events})


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        path = self.root / "catalog.json"
        path.write_text(json.dumps(catalog_raw()), encoding="utf-8")
        self.catalog = load_catalog(str(path))
        self.slot = validate_slot_data({
            "schema": "pragmata.slot/3", "catalog_sha256": self.catalog.sha256, "protocol_version": 1,
            "world_version": "test", "auto_client_goal": False, "is_research": True,
            "options": {"location_set": "all", "item_pool_mode": "vanilla_shuffle"},
            "location_ids": sorted([LOC_SW, LOC_LIM, LOC_STASIS]), "item_ids_in_pool": [170000000001]},
            self.catalog)
        self.journal = self.new_journal()

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def new_journal(self, name="j.sqlite"):
        j = Journal(str(self.root / name))
        j.bind_identity(Identity(schema_version=1, game=AP_GAME, seed=SEED, team=0, slot=SLOT,
                                 save_attestation=None))
        return j

    def source(self, **kw):
        bind = load_weapon_rack_bindings(self.catalog, self.slot.location_ids)
        return WeaponRackCheckSource(self.journal, self.catalog, self.slot, seed=SEED, slot_name=SLOT,
                                     bindings=bind, **kw)

    def primed(self, **kw):
        src = self.source(**kw)
        step = src.observe(block([]))                   # first read: empty ring -> floor 0
        self.assertTrue(step.baseline_changed)
        return src


class Bindings(Fixture):
    def test_contract_rows_bound(self):
        b = load_weapon_rack_bindings(self.catalog)
        self.assertEqual(sorted(b), [SHOCKWAVE, DECOY])   # Lim not implemented, Stasis has no campaign rack
        self.assertEqual(b[SHOCKWAVE].ap_code, LOC_SW)
        self.assertEqual(b[SHOCKWAVE].spawn_ids, frozenset({G1, G2}))   # lowercased; st80 rack dropped
        self.assertEqual(sorted(load_weapon_rack_bindings(self.catalog, self.slot.location_ids)), [SHOCKWAVE])

    def test_bad_rows_fail_closed(self):
        for mutate in (
            lambda r: r["locations"].append(dict(r["locations"][1], ap_code=1)),          # weapon bound twice
            lambda r: r["locations"][0]["detection"].update(unit_hash=5),               # unit_hash differs
            lambda r: r["locations"][1]["detection"]["world_pickup"]["racks"][0].update(spawn_id=G2),
            lambda r: r["locations"][0]["detection"]["world_pickup"]["racks"][0].update(stage="st14"),
            lambda r: r["locations"][0]["detection"]["world_pickup"].update(racks=[]),
            lambda r: r["locations"][0]["detection"]["world_pickup"]["racks"][0].update(position=[1, 2]),
        ):
            raw = catalog_raw()
            mutate(raw)
            with self.assertRaises(CatalogError):
                rack_bindings_from_catalog_raw(raw)
        int_sid = catalog_raw()
        int_sid["locations"][1]["detection"]["world_pickup"]["racks"][0]["spawn_id"] = 12345
        self.assertEqual(rack_bindings_from_catalog_raw(int_sid)[DECOY].spawn_ids, frozenset({12345}))

    def test_changed_catalog_file_refused(self):
        Path(self.catalog.source_path).write_text(json.dumps(catalog_raw()) + " ", encoding="utf-8")
        with self.assertRaises(CatalogError):
            load_weapon_rack_bindings(self.catalog)


class Acceptance(Fixture):
    def outcomes(self, step):
        return [(d.wseq, d.outcome, d.reason) for d in step.decisions]

    def test_success_flip_sends_once(self):
        src = self.primed()
        step = src.observe(block([ev(0)]))
        self.assertEqual(self.outcomes(step), [(0, ACCEPT, "first_take")])
        self.assertEqual((step.decisions[0].location_id, step.decisions[0].match), (LOC_SW, "spawn_id"))
        self.assertEqual(self.journal.pending_checks(), [LOC_SW])
        self.assertTrue(src.observe(block([ev(0)])).stale)
        step = src.observe(block([ev(0), ev(1, spawn_id=G2, position=list(P2))]))    # second rack, same weapon
        self.assertEqual(self.outcomes(step), [(1, ALREADY_CHECKED, "location_already_checked")])
        self.assertEqual((self.journal.accepted_event_count(), self.journal.pending_checks()), (1, [LOC_SW]))

    def test_retake_and_failed_take_ignored(self):
        src = self.primed()
        step = src.observe(block([ev(0, is_get_before=True), ev(1, is_get_after=False)]))
        self.assertEqual(self.outcomes(step), [(0, IGNORE, "retake"), (1, IGNORE, "take_not_confirmed")])
        self.assertEqual(self.journal.pending_checks(), [])
        self.assertEqual(src.settled, {"boot-1": [0, 1]})
        self.assertTrue(step.settled_changed)

    def test_not_sent_cases(self):
        src = self.primed()
        events = [ev(0, ap_grant_flag=True), ev(1, is_playable=False), ev(2, phase=10),
                  ev(3, spawn_id="00000000-0000-0000-0000-00000000abcd"),
                  ev(4, spawn_id=None, position=[0, 0, 0]),
                  ev(5, spawn_id=None, position=None, position_source=None),
                  ev(6, is_get_after=None), ev(7, is_get_before=None),
                  ev(8, weapon_id=DECOY), ev(9, weapon_id=None), ev(10, spawn_id=G3)]
        step = src.observe(block(events))
        self.assertEqual(self.outcomes(step), [
            (0, IGNORE, "ap_grant_flag"), (1, QUARANTINE, "not_playable"), (2, QUARANTINE, "not_playable"),
            (3, QUARANTINE, "no_rack_match"), (4, QUARANTINE, "no_rack_match"), (5, QUARANTINE, "no_rack_match"),
            (6, QUARANTINE, "after_unknown"), (7, QUARANTINE, "before_unknown"),
            (8, IGNORE, "weapon_not_bound"), (9, IGNORE, "weapon_not_bound"), (10, QUARANTINE, "no_rack_match")])
        self.assertEqual(self.journal.pending_checks(), [])
        q = [json.loads(e["detail"]) for e in self.journal.quarantine_entries() if e["kind"] == UNATTRIBUTED_KIND]
        self.assertEqual([x["wseq"] for x in q], [1, 2, 3, 4, 5, 6, 7, 10])
        self.assertGreater(q[3]["distance"], 100)                        # nearest Shockwave rack, metres
        self.assertEqual(q[0]["candidates"], [LOC_SW])

    def test_in_sim_ignored_and_log_only(self):
        src = self.primed()
        step = src.observe(block([ev(0), log_ev(1), log_ev(2, "acquire_weapon_item", ap_grant_flag=True)]),
                           in_sim=True)
        self.assertEqual(self.outcomes(step), [(0, IGNORE, "training_sim"), (1, LOG_ONLY, "log_only_kind"),
                                               (2, LOG_ONLY, "log_only_kind")])
        step = src.observe(block([ev(0), log_ev(1), log_ev(2, "acquire_weapon_item"), ev(3)]))   # after the sim
        self.assertEqual(self.outcomes(step), [(3, ACCEPT, "first_take")])

    def test_position_fallback_within_radius(self):
        src = self.primed()
        near = [P2[0] + 2.0, P2[1], P2[2] + 2.0]                        # 2.83 m
        step = src.observe(block([ev(0, spawn_id=None, position=near)]))
        d = step.decisions[0]
        self.assertEqual((d.outcome, d.match, d.distance), (ACCEPT, "position", 2.828))

    def test_ring_baseline_never_sent(self):
        src = self.source()
        step = src.observe(block([ev(0), ev(1)], next_wseq=2))
        self.assertEqual((step.decisions, step.counts["baseline"], src.baseline), ((), 2, {"boot-1": 2}))
        step = src.observe(block([ev(0), ev(1), ev(2, spawn_id=G2)]))
        self.assertEqual(self.outcomes(step), [(2, ACCEPT, "first_take")])
        step = src.observe(block([ev(0)], boot="boot-2"))              # a new boot mid-run: no floor
        self.assertEqual(self.outcomes(step), [(0, ALREADY_CHECKED, "location_already_checked")])

    def test_dedupe_across_restart(self):
        src = self.primed()
        events = [ev(0), ev(1, is_get_before=True), ev(2, is_playable=False), log_ev(3)]
        src.observe(block(events))
        before = (self.journal.accepted_event_count(), self.journal.quarantine_count())
        base, settled = src.baseline, src.settled
        again = self.source(baseline=base, settled=settled)             # bridge restart, same game boot
        step = again.observe(block(events + [ev(4, spawn_id=G2)]))
        self.assertFalse(step.baseline_changed)
        self.assertEqual((step.counts["repeat"], self.outcomes(step)),
                         (4, [(4, ALREADY_CHECKED, "location_already_checked")]))
        self.assertEqual((self.journal.accepted_event_count(), self.journal.quarantine_count()), before)

    def test_confirmed_location_and_block_states(self):
        self.journal.sync_confirmed_from_server([LOC_SW])
        src = self.primed()
        self.assertEqual(self.outcomes(src.observe(block([ev(0)]))),
                         [(0, ALREADY_CHECKED, "location_already_checked")])
        self.assertEqual(src.observe(block([], enabled=False)).ignored, "disabled")
        self.assertEqual(src.observe(block([], known=False)).ignored, "unknown")
        self.assertEqual(src.observe(block([], next_wseq=0)).ignored, "wseq_regression")


def inspect_ev(wseq, **over):
    e = {"wseq": wseq, "kind": "rack_inspect", "weapon_id": SHOCKWAVE, "rack_weapon_id": SHOCKWAVE,
         "shown_as": None, "position": {"x": P1[0], "y": P1[1], "z": P1[2]}, "context_id": G1,
         "game_timestamp": 2000 + wseq}
    e.update(over)
    return e


class Inspect(Fixture):
    def test_parse_tolerant(self):
        b = block([inspect_ev(0), {"kind": "rack_inspect", "wseq": 1, "weapon_id": "bad"}, ev(2)])
        self.assertEqual([e.kind for e in b.events], ["rack_inspect", "rack_get"])
        e = b.events[0]
        self.assertEqual((e.weapon_id, e.rack_weapon_id, e.shown_as, e.spawn_id, e.position),
                         (SHOCKWAVE, SHOCKWAVE, None, G1, tuple(P1)))

    def test_flag_off_log_only(self):
        src = self.primed()
        step = src.observe(block([inspect_ev(0)]))
        self.assertEqual([(d.outcome, d.reason) for d in step.decisions], [(LOG_ONLY, "log_only_kind")])
        self.assertEqual(self.journal.pending_checks(), [])

    def test_inspect_sends_once_then_take_no_double(self):
        src = self.primed(check_on_inspect=True)
        step = src.observe(block([inspect_ev(0)]))
        self.assertEqual([(d.outcome, d.reason, d.match) for d in step.decisions], [(ACCEPT, "first_inspect", "spawn_id")])
        self.assertEqual(self.journal.pending_checks(), [LOC_SW])
        step = src.observe(block([inspect_ev(0), inspect_ev(1, context_id=G2), ev(2)]))
        self.assertEqual([d.outcome for d in step.decisions], [ALREADY_CHECKED, ALREADY_CHECKED])
        self.assertEqual((self.journal.accepted_event_count(), self.journal.pending_checks()), (1, [LOC_SW]))

    def test_inspect_position_and_rejections(self):
        src = self.primed(check_on_inspect=True)
        step = src.observe(block([
            inspect_ev(0, weapon_id=DECOY, rack_weapon_id=DECOY),                       # not in slot
            inspect_ev(1, rack_weapon_id=DECOY),                                        # rack weapon mismatch
            inspect_ev(2, context_id=None, position={"x": 0, "y": 0, "z": 0}),          # too far
            inspect_ev(3, context_id=None)]))                                           # position match
        self.assertEqual([(d.outcome, d.reason) for d in step.decisions],
                         [(IGNORE, "weapon_not_bound"), (IGNORE, "rack_weapon_mismatch"),
                          (QUARANTINE, "no_rack_match"), (ACCEPT, "first_inspect")])
        self.assertEqual(step.decisions[3].match, "position")

    def test_take_without_inspect_still_works(self):
        src = self.primed(check_on_inspect=True)
        step = src.observe(block([ev(0)]))
        self.assertEqual([(d.outcome, d.reason) for d in step.decisions], [(ACCEPT, "first_take")])


class SessionWiring(Fixture):
    def session(self, run):
        run.mkdir(exist_ok=True)
        sess = RunnerSession(journal=self.journal, catalog=None, table=None, masks={}, state_unit_bindings={},
                              seed=SEED, slot_name=SLOT, run_dir=run)
        sess._wr = WeaponRackCheckSource(
            self.journal, self.catalog, self.slot, seed=SEED, slot_name=SLOT,
            bindings=load_weapon_rack_bindings(self.catalog, self.slot.location_ids),
            baseline=sess._wr_base, settled=sess._wr_settled)
        return sess

    def raw(self, events=None, extra=None):
        r = {"scene": {"current_hashes": [7]}}
        if events is not None:
            r["weapon_pickups"] = {
                "schema": SCHEMA, "enabled": True, "known": True, "state": "armed", "blocker": None,
                "truncated": False, "boot_id": "boot-1", "next_wseq": events[-1]["wseq"] + 1 if events else 0,
                "dropped": 0, "hooks": {k: "armed" for k in METHODS}, "position_ready": True,
                "spawn_id_ready": True, "spawn_read_errors": 0, "last_error": None, "events": events}
        r.update(extra or {})
        return r

    def test_no_block_bad_block_accept_and_echo_release(self):
        run = self.root / "run"
        sess = self.session(run)
        snap = types.SimpleNamespace(sequence=1)
        sess._observe_weapon_racks(self.raw(), snap, in_sim=False)
        self.assertEqual(sess.counters["wr_no_block"], 1)
        for _ in range(2):
            sess._observe_weapon_racks(self.raw(extra={"weapon_pickups": {"schema": SCHEMA}}), snap, in_sim=False)
        self.assertEqual(sess.counters["wr_block_invalid"], 2)
        sess._observe_weapon_racks(self.raw([]), snap, in_sim=False)                 # first read: floor 0
        # An AP copy of the weapon flipped 0x80 earlier: the location is echo-quarantined.
        exp = sess._echo.expect(SHOCKWAVE, kind="weapon_acquire", mask=0x80, location_ids=[LOC_SW],
                                delivery_ref="receipt=0")
        self.journal.mark_check_pending(LOC_SW)
        self.assertEqual(sess._echo.filter_sendable([LOC_SW])[0], [])
        sess._echo.settle(exp, confirmed=True)
        sess._observe_weapon_racks(self.raw([ev(0), ev(1, is_get_before=True)]), snap, in_sim=False)
        self.assertEqual((sess.counters["wr_accept_new"], sess.counters["wr_ignored"], sess.counters["wr_echo_released"]), (1, 1, 1))
        self.assertFalse(sess._echo.is_quarantined(LOC_SW))
        sess._log.close()
        lines = [json.loads(l) for l in (run / "run_log.jsonl").read_text(encoding="utf-8").splitlines()]
        kinds = [l["event"] for l in lines]
        self.assertEqual(kinds.count("weapon_rack_block_invalid"), 1)
        self.assertEqual([(l["wseq"], l["outcome"]) for l in lines if l["event"] == "weapon_rack"],
                         [(0, "accept"), (1, "ignore")])
        self.assertIn("weapon_rack_echo_release", kinds)
        self.assertEqual(json.loads((run / WR_BASE_NAME).read_text())["boots"], {"boot-1": 0})
        self.assertEqual(json.loads((run / WR_SETTLED_NAME).read_text())["boots"], {"boot-1": [1]})
        resumed = self.session(run)                                                 # restart: state reloaded
        self.assertEqual((resumed._wr_base, resumed._wr_settled), ({"boot-1": 0}, {"boot-1": [1]}))
        resumed._observe_weapon_racks(self.raw([ev(0), ev(1, is_get_before=True)]), snap, in_sim=False)
        self.assertEqual((resumed.counters["wr_accept_new"], resumed.counters["wr_ignored"]), (0, 0))
        resumed._log.close()

    def raw_sup(self, events, skipped_ts=None):
        r = self.raw(events)
        if skipped_ts is not None:
            r["weapon_pickups"]["rack_suppress"] = {"enabled": True, "dropped": 0, "decisions": [
                {"weapon_id": SHOCKWAVE, "rack_weapon_id": SHOCKWAVE, "spawn_id": G1, "skipped": True,
                 "reason": "suppressed", "game_timestamp": skipped_ts}]}
        return r

    def test_inspect_flow_placeholder_and_markers(self):
        sess = self.session(self.root / "run2")
        sess.rack_check_on_inspect = True
        sess.rack_placeholder_qty = 100
        sess.rack_markers_root = str(self.root / "data")
        mk = self.root / "data" / "pragmata_ap" / "rack_markers.json"
        snap = types.SimpleNamespace(sequence=1)
        sess._observe_weapon_racks(self.raw([]), snap, in_sim=False)
        self.assertEqual(json.loads(mk.read_text()), {"schema": "pragmata.rack_markers/1",
                                                      "pending_weapon_ids": [SHOCKWAVE]})
        sess._observe_weapon_racks(self.raw([inspect_ev(0)]), snap, in_sim=False)
        self.assertEqual(json.loads(mk.read_text())["pending_weapon_ids"], [])
        self.assertEqual(self.journal.pending_checks(), [LOC_SW])
        # inspect alone: no placeholder
        self.assertEqual(sess.counters["wr_placeholder_new"], 0)
        sess._observe_weapon_racks(self.raw_sup([inspect_ev(0), ev(1)], skipped_ts=1001), snap, in_sim=False)
        self.assertEqual((sess.counters["wr_accept_new"], sess.counters["wr_already_checked"], sess.counters["wr_placeholder_new"]), (1, 1, 1))
        self.assertEqual(self.journal.accepted_event_count(), 1)                    # take did not double-send
        sess._observe_weapon_racks(self.raw_sup([inspect_ev(0), ev(1), ev(2, spawn_id=G2, position=list(P2))],
                                                skipped_ts=1002), snap, in_sim=False)
        # idempotent per location
        self.assertEqual((sess.counters["wr_placeholder_new"], sess.counters["wr_placeholder_dup"]), (1, 1))
        sess._log.close()

    def test_flags_off_unchanged(self):
        sess = self.session(self.root / "run3")
        sess.rack_placeholder_qty = 100
        snap = types.SimpleNamespace(sequence=1)
        sess._observe_weapon_racks(self.raw([]), snap, in_sim=False)
        sess._observe_weapon_racks(self.raw([inspect_ev(0)]), snap, in_sim=False)
        self.assertEqual((self.journal.pending_checks(), sess.counters["wr_log_only"]), ([], 1))
        sess._observe_weapon_racks(self.raw_sup([inspect_ev(0), ev(1)], skipped_ts=1001), snap, in_sim=False)
        self.assertEqual((self.journal.pending_checks(), sess.counters["wr_placeholder_new"]), ([LOC_SW], 1))
        self.assertFalse((self.root / "data").exists())                              # markers off: nothing written
        sess._log.close()


if __name__ == "__main__":
    unittest.main()
