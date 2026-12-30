"""Save-aware delivery + wrong-save guard (journal extension, save_observer parser, runner wiring)."""
from __future__ import annotations

import concurrent.futures
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

from bridge.journal import (  # noqa: E402
    SUPPORTED_DELIVERY_ITEM_ID as ITEM, DeliveryError, DeliveryState, Identity, Journal, init_save_tracking)
from bridge.save_observer import (  # noqa: E402
    SaveObserverError, build_fingerprint, classify_fingerprint, missing_markers, parse_save_observer)
# noqa: E402
from live_runner.constants import SAVE_BOOT_DEAD_SECONDS, SAVE_GUARD_LINEAGE_EXTRA_POLLS, SAVE_GUARD_SETTLE_POLLS
from live_runner.session import RunnerSession  # noqa: E402
from tests.support.patch_runner import patch_grant_kind_of  # noqa: E402

IDENT = Identity(schema_version=1, game="Pragmata Prototype", seed="S", team=0, slot="P1", save_attestation=None)


def _journal(tmp: str) -> Journal:
    j = Journal(os.path.join(tmp, "j.sqlite"))
    j.bind_identity(IDENT)
    return j


def _deliver(j: Journal, idx: int, state=DeliveryState.DELIVERED) -> int:
    j.record_receipt(idx, ITEM, 1000 + idx, 1, 0)
    did = j.record_delivery_intent(idx, ITEM)
    j.resolve_delivery(did, state)
    return did


def _states(j: Journal) -> dict:
    return {r["receipt_idx"]: r["save_state"] for r in j.save_tracking_rows() if r["save_state"] != "redelivered"}


def _block(boot, saves=(), loads=(), hook=True):
    ev = lambda seq, t, slot=0: {"seq": seq, "slot": slot, "time": t, "clock": 1.0, "source": "hook"}  # noqa: E731
    return {"save_observer": {"schema": 1, "enabled": True, "boot_id": boot, "hook_installed": hook,
                              "hook_target": "app.SaveDataManager.notifyProcessResult",
                              "save_count": len(saves), "saves": [ev(*s) for s in saves],
                              "load_count": len(loads), "loads": [ev(*s) for s in loads], "errors": []}}


def _raw(play, chapters, total=0, **blk):
    raw = {"campaign_state": {"known": True, "fields": {"campaign_hash": 7, "playthrough_count": play,
                                                        "total_clear_count": total}},
           "chapter_state": {"known": True, "contexts": [{"chapter_hash": c, "cleared": 1} for c in chapters]}}
    return raw


class JournalSaveTracking(unittest.TestCase):
    def test_plain_journal_unchanged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = _journal(tmp)
            _deliver(j, 0)
            self.assertFalse(j.save_tracking_enabled)
            self.assertEqual(j.redeliverable_receipts(), set())
            with self.assertRaises(DeliveryError):
                j.record_delivery_intent(0, ITEM)        # second intent still refused
            names = {r[0] for r in j._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(names & {"save_tracking", "save_events", "save_transitions", "save_fingerprint"})
            j.close()

    def test_legacy_rows_untracked_never_redelivered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = _journal(tmp)
            _deliver(j, 0)
            init_save_tracking(j)
            init_save_tracking(j)                        # idempotent
            self.assertEqual(_states(j), {0: "untracked"})
            self.assertEqual(j.mark_unsaved_for_redelivery("B2", is_weapon=lambda i, it: False)["redeliver"], [])
            j.close()

    def test_save_marks_then_one_redelivery(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = init_save_tracking(_journal(tmp))
            _deliver(j, 0)
            j.stamp_delivered_rows("B1", tracked=True)
            self.assertEqual(j.record_save_event("B1", "save", 1, 0, time.time() + 1), 0)   # inside the margin
            self.assertEqual(j.record_save_event("B1", "save", 2, 0, time.time() + 5), 1)
            self.assertIsNone(j.record_save_event("B1", "save", 2, 0, time.time() + 5))     # idempotent
            _deliver(j, 1)
            _deliver(j, 2)
            _deliver(j, 3, DeliveryState.FAILED)
            j.stamp_delivered_rows("B1", tracked=True)
            self.assertEqual(_states(j), {0: "saved", 1: "unsaved", 2: "unsaved"})
            self.assertEqual(j.mark_unsaved_for_redelivery("B1", is_weapon=lambda i, it: False)["redeliver"], [])
            self.assertEqual(j.mark_unsaved_for_redelivery("B2", is_weapon=lambda i, it: False)["redeliver"], [])
            j.set_boot_complete("B1", True, "test")    # only a boot seen to END is re-deliverable
            res = j.mark_unsaved_for_redelivery("B2", is_weapon=lambda i, it: i == 2)
            self.assertEqual((res["redeliver"], res["redeliver_blocked_weapon"]), ([1], [2]))
            self.assertEqual(j.mark_unsaved_for_redelivery("B2", is_weapon=lambda i, it: False)["redeliver"], [])
            self.assertEqual(j.redeliverable_receipts(), {1})
            with self.assertRaises(DeliveryError):
                j.record_delivery_intent(0, ITEM)        # saved: never again
            with self.assertRaises(DeliveryError):
                j.record_delivery_intent(2, ITEM)        # weapon: stays pending
            new = j.record_delivery_intent(1, ITEM)      # the ONE re-delivery
            self.assertEqual(j.redeliverable_receipts(), set())
            with self.assertRaises(DeliveryError):
                j.record_delivery_intent(1, ITEM)
            j.resolve_delivery(new, DeliveryState.DELIVERED)
            j.stamp_delivered_rows("B2", tracked=True)
            j.set_boot_complete("B2", True, "test")
            res = j.mark_unsaved_for_redelivery("B3", is_weapon=lambda i, it: False)
            self.assertEqual((res["redeliver"], res["redeliver_exhausted"]), ([], [1]))
            kinds = [(t["old_state"], t["new_state"]) for t in j.save_transitions() if t["receipt_idx"] == 1]
            self.assertIn(("redeliver", "redelivered"), kinds)
            j.close()

    def test_redeliver_weapons_flag_one_redelivery_then_exhausted(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = init_save_tracking(_journal(tmp))
            _deliver(j, 0)
            _deliver(j, 1)
            j.stamp_delivered_rows("B1", tracked=True)
            j.set_boot_complete("B1", True, "test")
            wp = lambda i, it: i == 1                    # noqa: E731
            res = j.mark_unsaved_for_redelivery("B2", is_weapon=wp, redeliver_weapons=True)
            self.assertEqual((res["redeliver"], res["redeliver_blocked_weapon"]), ([0, 1], []))
            self.assertEqual(j.redeliverable_receipts(), {0, 1})
            new = j.record_delivery_intent(1, ITEM)      # the ONE weapon re-delivery
            with self.assertRaises(DeliveryError):
                j.record_delivery_intent(1, ITEM)
            j.resolve_delivery(new, DeliveryState.DELIVERED)   # e.g. already_owned: clean no-call settle
            j.stamp_delivered_rows("B2", tracked=True)
            self.assertEqual(sorted(r["save_state"] for r in j.save_tracking_rows() if r["receipt_idx"] == 1),
                             ["redelivered", "unsaved"])      # 'saved' only after a later save
            j.set_boot_complete("B2", True, "test")
            res = j.mark_unsaved_for_redelivery("B3", is_weapon=wp, redeliver_weapons=True)
            self.assertEqual((res["redeliver"], res["redeliver_exhausted"]), ([], [1]))
            j.close()

    def test_unhealthy_boot_and_ambiguous_never_redelivered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = init_save_tracking(_journal(tmp))
            _deliver(j, 0)
            j.stamp_delivered_rows("B1", tracked=False)
            j.record_receipt(1, ITEM, 1001, 1, 0)
            j.record_delivery_intent(1, ITEM)
            j.mark_unresolved_deliveries_ambiguous()
            j.stamp_delivered_rows("B1", tracked=True)
            j.set_boot_complete("B1", True, "test")
            self.assertEqual(_states(j), {0: "untracked"})
            self.assertEqual(j.mark_unsaved_for_redelivery("B2", is_weapon=lambda i, it: False)["redeliver"], [])
            j.close()

    def test_fingerprint_once_and_replace_quarantined(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j = init_save_tracking(_journal(tmp))
            self.assertTrue(j.set_save_fingerprint({"slot": 1}, boot_id="B1"))
            self.assertFalse(j.set_save_fingerprint({"slot": 2}, boot_id="B2"))
            self.assertEqual(j.save_fingerprint(), {"slot": 1})
            self.assertTrue(j.set_save_fingerprint({"slot": 2}, boot_id="B2", replace=True))
            self.assertEqual([q["kind"] for q in j.quarantine_entries()], ["save_change_accepted"])
            j.close()


class SaveObserverParser(unittest.TestCase):
    def test_parse_and_fingerprint(self):
        self.assertIsNone(parse_save_observer({}))
        with self.assertRaises(SaveObserverError):
            parse_save_observer({"save_observer": {"schema": 2}})
        blk = parse_save_observer(_block("B1", saves=[(1, 100.0)], loads=[(1, 90.0, 3)]))
        self.assertTrue(blk.healthy_for("B1") and not blk.healthy_for("B2"))
        broken = _block("B1")
        broken["save_observer"]["errors"] = ["hook_failed:saveGameData"]
        self.assertFalse(parse_save_observer(broken).healthy_for("B1"))
        fp = build_fingerprint(_raw(1, [1, 2]), blk)
        self.assertEqual(fp, {"slot": 3, "cleared": [1, 2], "cleared_count": 2, "total_clear_count": 0,
                              "playthrough_count": 1})
        self.assertEqual(classify_fingerprint(fp, dict(fp, slot=4)), ("warn_slot", ["slot:3->4"]))
        # Auto (0) <-> last manual slot is one lineage; a different manual slot still warns; progress still blocks
        self.assertEqual(classify_fingerprint(fp, dict(fp, slot=0)), ("ok", []))
        a0 = dict(fp, slot=0, manual_slot=3)
        self.assertEqual(classify_fingerprint(a0, dict(fp, slot=3)), ("ok", []))
        self.assertEqual(classify_fingerprint(a0, dict(fp, slot=4)), ("warn_slot", ["slot:0->4"]))
        self.assertEqual(classify_fingerprint(dict(fp, slot=0), dict(fp, slot=3))[0], "warn_slot")  # unknown manual
        self.assertEqual(classify_fingerprint(a0, dict(fp, slot=3, cleared=[1], cleared_count=1))[0], "block")
        self.assertEqual(classify_fingerprint(fp, dict(fp, slot=0, playthrough_count=2))[0], "block")
        self.assertEqual(classify_fingerprint(fp, dict(fp, cleared=[1], cleared_count=1))[0], "block")
        self.assertEqual(classify_fingerprint(fp, dict(fp, cleared=[1, 2, 3], cleared_count=3))[0], "ok")
        self.assertEqual(missing_markers({5, 6}, {5: 1}, True), [6])
        self.assertIsNone(missing_markers({5}, {}, False))


class RunnerSaveRobustness(unittest.TestCase):
    def _session(self, tmp, j, **kw):
        sess = RunnerSession(journal=j, catalog=None, table=None, masks={}, state_unit_bindings={}, seed="S",
                              slot_name="P1", run_dir=Path(tmp), state_dir=Path(tmp), **kw)
        sess.grants = "proven"                           # grant pipeline replaced below (decisions only)
        sess.descriptor_for_receipt = lambda r: "weapon" if r.index == 2 else "key"
        sess._ready_gate_reason = lambda: None
        sess._weapon_gate_reason = lambda: None
        fut = concurrent.futures.Future()
        fut.set_result(({}, [], None))
        sess.submitted = []
        sess._executor = types.SimpleNamespace(submit=lambda fn, idx: (sess.submitted.append(idx), fut)[1])
        return sess

    def _snap(self, boot):
        return types.SimpleNamespace(boot_id=boot, inventory_known=True, known_quantities=lambda: {})

    def test_flags_off_decisions_unchanged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire" if d == "weapon" else "k"):
            j = _journal(tmp)
            _deliver(j, 0)
            j.record_receipt(1, ITEM, 1001, 1, 0)
            sess = self._session(tmp, j)
            sess._wg_ready_since = 0.0
            sess.observe = None                          # the save step is reached only through flags
            sess.process_receipts()
            self.assertEqual(sess.submitted, [1])
            self.assertEqual(sess.counters["grant_skip_delivered"], 1)
            self.assertFalse(j.save_tracking_enabled)
            j.close()

    def test_crash_before_save_redelivers_once_not_weapons(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire" if d == "weapon" else "k"):
            j = _journal(tmp)
            sess = self._session(tmp, j, save_aware=True)
            sess._wg_ready_since = 0.0
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            for i in (0, 1, 2):
                _deliver(j, i)
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            sess._handled |= {0, 1, 2}
            # crash: no save observed; new boot loads
            sess._observe_save(_block("B2", loads=[(1, time.time())]), self._snap("B2"))
            self.assertEqual(_states(j), {0: "redeliver", 1: "redeliver", 2: "redeliver_blocked_weapon"})
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0, 1])
            self.assertEqual(sess.counters["grant_redeliver"], 2)
            j.close()

    def test_redeliver_weapons_flag_runner(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire" if d == "weapon" else "k"):
            j = _journal(tmp)
            sess = self._session(tmp, j, save_aware=True, redeliver_weapons=True)
            sess._wg_ready_since = 0.0
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            for i in (0, 1, 2):
                _deliver(j, i)
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            sess._handled |= {0, 1, 2}
            sess._observe_save(_block("B2", loads=[(1, time.time())]), self._snap("B2"))
            self.assertEqual(_states(j), {0: "redeliver", 1: "redeliver", 2: "redeliver"})
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0, 1, 2])      # weapon 2 goes through the normal weapon path
            self.assertEqual(sess.counters["grant_redeliver"], 3)
            j.close()

    def test_boot_end_not_seen_is_not_redelivered_then_stale_completes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j = _journal(tmp)
            now = [100.0]
            sess = self._session(tmp, j, save_aware=True, clock=lambda: now[0])
            sess._wg_ready_since = 0.0
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            _deliver(j, 0)
            sess._observe_save(_block("B1", loads=[(1, 1.0)]), self._snap("B1"))
            # runner restarted before B1 ended: the new process never saw B1 end -> no re-delivery
            sess2 = self._session(tmp, j, save_aware=True, clock=lambda: now[0])
            sess2._wg_ready_since = 0.0
            sess2._observe_save(_block("B2", loads=[(1, 1.0)]), self._snap("B2"))
            self.assertEqual(_states(j), {0: "unsaved"})
            # a run that watched B2's observer go stale (game gone) completes it
            _deliver(j, 1)
            sess2._observe_save(_block("B2", loads=[(1, 1.0)]), self._snap("B2"))
            now[0] += SAVE_BOOT_DEAD_SECONDS
            sess2._save_boot_stale("B2")
            sess3 = self._session(tmp, j, save_aware=True, clock=lambda: now[0])
            sess3._wg_ready_since = 0.0
            sess3._observe_save(_block("B3", loads=[(1, 1.0)]), self._snap("B3"))
            self.assertEqual(_states(j), {0: "unsaved", 1: "redeliver"})
            j.close()

    def _load(self, sess, boot, seq, slot, raw, polls=3):
        blk = _block(boot, loads=[(seq, 1.0, slot)])
        raw = dict(raw, **blk)
        for _ in range(polls):
            sess._observe_save(raw, self._snap(boot))

    def _guard(self, tmp, j, **kw):
        sess = self._session(tmp, j, save_guard=True, **kw)
        sess._wg_ready_since = 0.0
        return sess

    def test_guard_bind_slot0_copy_warn_older_block_return_unblock(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j = _journal(tmp)
            j.record_receipt(0, ITEM, 1000, 1, 0)
            sess = self._guard(tmp, j)
            sess.process_receipts()
            self.assertEqual((sess.submitted, sess.counters["grant_save_guard_deferred"]), ([], 1))   # pending
            self._load(sess, "B1", 2, 4, _raw(0, [1, 2, 3]), polls=2)                           # not yet settled
            self.assertIsNone(j.save_fingerprint())
            self._load(sess, "B1", 2, 4, _raw(0, [1, 2, 3]), polls=1)
            self.assertEqual(j.save_fingerprint()["slot"], 4)                                   # bound
            self._load(sess, "B1", 3, 5, _raw(0, [1, 2, 3]))                                    # copy: warn + rebind
            self.assertIsNone(sess._wrong_save)
            self.assertEqual((j.save_fingerprint()["slot"], sess.counters["save_slot_changed"]), (5, 1))
            self._load(sess, "B1", 4, 1, _raw(0, [1]))                                          # older save
            self.assertIn("older", sess._wrong_save)
            self.assertEqual([q["kind"] for q in j.quarantine_entries()], ["wrong_save_suspected"])
            sess.process_receipts()
            self.assertEqual(sess.submitted, [])
            self._load(sess, "B1", 5, 5, _raw(0, [1, 2, 3, 4]))                                 # bound save again
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(j.save_fingerprint()["cleared_count"], 4)
            self._load(sess, "B1", 6, 5, _raw(1, [1, 2, 3, 4]))                                 # other playthrough
            self.assertIn("playthrough", sess._wrong_save)
            j.close()


H1, H2 = 1110, 2220                                      # unit hashes of two UNIQUE (weapon) deliveries


def _units(seq, bits):
    return {"state_units": {"schema": "pragmata.state_units/2", "known": True, "version": 1, "read_sequence": seq,
                            "units": [{"hash": h, "bits": b} for h, b in sorted(bits.items())]}}


class LineageGuard(unittest.TestCase):
    """Wrong-save guard identifies the save LINEAGE (saved unique deliveries present), not only chapter progress."""

    def _sess(self, tmp, saved=(0,), **kw):
        j = _journal(tmp)
        sess = RunnerSaveRobustness._session(self, tmp, j, save_guard=True, **kw)
        sess._wg_ready_since = 0.0
        sess.masks = {H1: 0x80, H2: 0x80}
        sess.descriptor_for_receipt = lambda r: types.SimpleNamespace(inventory_resource_id=H1 if r.index == 0 else H2)
        init_save_tracking(j)
        for i in saved:
            _deliver(j, i)
        j.stamp_delivered_rows("B1", tracked=True)
        for i, _ in enumerate(saved):
            j.record_save_event("B1", "save", 10 + i, 4, time.time() + 5)   # Shelter save to game slot 4
        return j, sess

    def _load(self, sess, seq, slot, chapters, bits, boot="B1", base=100, polls=3):
        sn = base + seq * 100
        for k in range(polls):
            raw = dict(_raw(0, chapters), **_block(boot, loads=[(seq, 1.0, slot)]), **_units(sn + k, bits) if bits is not None else {})
            sess._observe_save(raw, types.SimpleNamespace(boot_id=boot, sequence=sn + k))

    def test_other_lineage_superset_blocks_without_rebind_then_back_unblocks(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._sess(tmp)
            self._load(sess, 1, 4, [4], {H1: 0x80})
            bound = j.save_fingerprint()
            self.assertEqual((bound["slot"], bound["cleared"]), (4, [4]))
            self._load(sess, 2, 1, [4, 5, 6], {H1: 0})                    # superset chapters, delivery missing
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            self.assertEqual(j.save_fingerprint(), bound)                 # NOT rebound / high-water not raised
            self._load(sess, 3, 4, [4], {H1: 0x80})                       # the bound lineage again
            self.assertIsNone(sess._wrong_save)
            self._load(sess, 4, 3, [4], {H1: 0x80 | 1})                   # same lineage copy in another slot
            self.assertIsNone(sess._wrong_save)
            self.assertEqual((j.save_fingerprint()["slot"], sess.counters["save_slot_changed"]), (3, 1))
            j.close()

    def test_unknown_bits_and_no_saved_unique_fall_back(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._sess(tmp)
            self._load(sess, 1, 4, [4], {H1: 0x80})
            self._load(sess, 2, 1, [4, 5], {H2: 0}, polls=3)               # unit unreadable (absent) -> unknown
            self.assertEqual(j.save_fingerprint()["slot"], 4)              # still waiting for readable bits
            self._load(sess, 2, 1, [4, 5], {H2: 0}, polls=SAVE_GUARD_LINEAGE_EXTRA_POLLS)   # then falls back
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(j.save_fingerprint()["slot"], 1)
            # no state_units block at all
            self._load(sess, 3, 2, [4, 5], None, polls=3 + SAVE_GUARD_LINEAGE_EXTRA_POLLS)
            self.assertIsNone(sess._wrong_save)
            j.close()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._sess(tmp, saved=())                            # nothing saved: today's behaviour
            self._load(sess, 1, 4, [4], {H1: 0})
            self._load(sess, 2, 1, [4, 5, 6], {H1: 0})
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(j.save_fingerprint()["slot"], 1)
            j.close()

    def test_stale_snapshot_bits_are_unknown(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._sess(tmp)
            self._load(sess, 1, 4, [4], {H1: 0x80})
            sess._guard_load_seq = 10 ** 6                                 # bits read BEFORE the load: not trusted
            lin = sess._lineage(dict(_units(105, {H1: 0})), types.SimpleNamespace(sequence=105), set())
            self.assertEqual((lin["missing"], lin["unknown"]), ([], [0]))
            j.close()

    def test_live35_perk_units_not_a_holder_never_block_same_save(self):
        # Hybrid Mode unit mask 0x80 but the AP grant sets 0x20 (and Cleanse stays 0): same save, Continue
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "perk_unlock"):
            j, sess = self._sess(tmp, saved=(0, 1))
            self._load(sess, 1, 4, [4], {H1: 0x20, H2: 0})
            self.assertIsNone(sess._wrong_save)
            self._load(sess, 2, 4, [4, 5], {H1: 0x20, H2: 0})
            self.assertIsNone(sess._wrong_save)
            j.close()

    def test_perk_seen_present_then_absent_in_other_save_blocks_and_lifts(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "perk_unlock"):
            j, sess = self._sess(tmp)
            self._load(sess, 1, 4, [4], {H1: 0x80})                       # holder proven: bit seen set
            self._load(sess, 2, 1, [4], {H1: 0})                          # another save lacking it
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            self.assertTrue(sess._wrong_save_lineage_only)
            # the bit returns after the load settled: the lineage-only block lifts and is logged
            sess._observe_save(dict(_raw(0, [4]), **_block("B1", loads=[(2, 1.0, 1)]), **_units(9999, {H1: 0x80})),
                               types.SimpleNamespace(boot_id="B1", sequence=9999))
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(sess.counters["save_guard_lifted"], 1)
            j.close()

    def test_first_bind_resets_lineage_baseline(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._sess(tmp, saved=(0, 1))
            self._load(sess, 1, 4, [4], {H1: 0x80, H2: 0})                 # H2 saved in another lineage
            self.assertEqual(j.save_fingerprint()["lineage_skip"], [1])
            self._load(sess, 2, 4, [4], {H1: 0x80, H2: 0})
            self.assertIsNone(sess._wrong_save)                           # no permanent block on H2
            self._load(sess, 3, 1, [4], {H1: 0, H2: 0x80})
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            self.assertEqual(j.save_fingerprint()["lineage_skip"], [1])   # skip list survives quiet rebinds
            j.close()

    def test_redelivery_marking_runs_once_load_not_blocked(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j = _journal(tmp)
            init_save_tracking(j)
            _deliver(j, 1)
            j.stamp_delivered_rows("B1", tracked=True)
            j.set_boot_complete("B1", True, "test")                        # B1 crashed before saving
            j.set_save_fingerprint({"slot": 4, "cleared": [4], "cleared_count": 1, "total_clear_count": 0,
                                    "playthrough_count": 0}, boot_id="B1")
            sess = RunnerSaveRobustness._session(self, tmp, j, save_guard=True, save_aware=True)
            sess._wg_ready_since = 0.0
            for seq, slot, ch in ((1, 1, [1]), (2, 4, [4])):
                for _ in range(4):
                    sess._observe_save(dict(_raw(0, ch), **_block("B2", loads=[(seq, 1.0, slot)])),
                                       types.SimpleNamespace(boot_id="B2", sequence=seq))
                if seq == 1:
                    self.assertIn("older", sess._wrong_save)
                    self.assertEqual(_states(j), {1: "unsaved"})           # blocked load: not marked
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(_states(j), {1: "redeliver"})                 # marked after the unblock
            j.close()


class AutosaveLoadGuard(unittest.TestCase):
    """Slot 0 = the autosave data000.bin; real autosave loads are evaluated like manual loads."""

    def _setup(self, tmp):
        j, sess = LineageGuard._sess(self, tmp)
        self.loads = []
        self.snapn = 0
        return j, sess

    def _poll(self, sess, ready, chapters, bits, polls=3, boot="B1"):
        for _ in range(polls):
            self.snapn += 1
            sess._wg_ready_since = 0.0 if ready else None
            raw = dict(_raw(0, chapters), **_block(boot, loads=list(self.loads)),
                       **(_units(self.snapn, bits) if bits is not None else {}))
            sess._observe_save(raw, types.SimpleNamespace(boot_id=boot, sequence=self.snapn))

    def _load(self, sess, slot, chapters, bits, reload=True, polls=3):
        if reload:
            self._poll(sess, False, chapters, bits, polls=2)              # title / loading screen: game reloaded
        self.loads.append((len(self.loads) + 1, 1.0, slot))
        self._poll(sess, True, chapters, bits, polls=polls)

    def _kinds(self, sess):
        return [e for e in sess._test_events if e[0] == "guard_load_classified"]

    def _watch(self, sess):
        sess._test_events = []
        orig = sess.log
        sess.log = lambda ev, **kw: (sess._test_events.append((ev, kw)), orig(ev, **kw))[1]

    def test_live17a_manual_load_blocks_then_real_autosave_load_evaluated(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._watch(sess)
            self._load(sess, 4, [4], {H1: 0x80}, reload=False)            # bind
            self.assertEqual(j.save_fingerprint()["slot"], 4)
            self._load(sess, 5, [4], {H1: 0})                             # old manual slot: lineage missing
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            bound = j.save_fingerprint()
            # the user loads 'Auto' (= #5's own state: the load autosaved it): real reload -> autosave, evaluated, still blocked
            self._load(sess, 0, [4], {H1: 0})
            self.assertEqual(self._kinds(sess)[0][1]["kind"], "autosave")
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            self.assertEqual(j.save_fingerprint(), bound)                 # still not rebound

    def test_correct_autosave_load_unblocks_and_binds_slot0(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._watch(sess)
            self._load(sess, 4, [4], {H1: 0x80}, reload=False)
            self._load(sess, 5, [4], {H1: 0})
            self.assertIsNotNone(sess._wrong_save)
            self._load(sess, 0, [4], {H1: 0x80})                          # good autosave
            self.assertIsNone(sess._wrong_save)
            self.assertEqual((j.save_fingerprint()["slot"], sess.counters["save_slot_changed"]), (0, 1))

    def test_wrong_autosave_blocks_without_rebind(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._load(sess, 4, [4], {H1: 0x80}, reload=False)
            bound = j.save_fingerprint()
            self._load(sess, 0, [4, 5], {H1: 0})
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            self.assertEqual(j.save_fingerprint(), bound)

    def test_continue_at_boot_is_autosave_and_binds_slot0(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._watch(sess)
            self._load(sess, 0, [4], {H1: 0x80}, reload=False)
            self.assertEqual(self._kinds(sess)[0][1]["reason"], "first_load_of_boot")
            self.assertEqual(j.save_fingerprint()["slot"], 0)
            self.assertIsNone(sess._wrong_save)

    def test_system_slot0_after_load_without_reload_ignored(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._watch(sess)
            self._load(sess, 4, [4], {H1: 0x80}, reload=False)
            self._load(sess, 5, [4], {H1: 0})                             # blocked
            self.assertIsNotNone(sess._wrong_save)
            bound = j.save_fingerprint()
            self._load(sess, 0, [4], {H1: 0x80}, reload=False)            # no reload seen: system event, ignored
            self.assertEqual(self._kinds(sess)[0][1]["kind"], "system")
            self.assertIsNotNone(sess._wrong_save)                        # NOT unblocked by it
            self.assertEqual(j.save_fingerprint(), bound)                 # no rebind to slot 0
            self.assertEqual(j.save_fingerprint()["slot"], 4)

    def test_ambiguous_slot0_evaluates_but_never_rebinds(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._setup(tmp)
            self._watch(sess)
            now = [0.0]
            sess._wg_clock = lambda: now[0]
            self._load(sess, 4, [4], {H1: 0x80}, reload=False)
            now[0] = 100.0                                                # long after the last load, no reload seen
            self._load(sess, 0, [4, 5], {H1: 0x80}, reload=False)
            self.assertEqual(self._kinds(sess)[0][1]["kind"], "ambiguous")
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(j.save_fingerprint()["slot"], 4)             # progress rise not adopted either
            self.assertEqual(j.save_fingerprint()["cleared_count"], 1)
            self.assertEqual(sess.counters["save_slot_changed"], 0)
            self._load(sess, 0, [4], {H1: 0}, reload=False)               # ambiguous but lineage-missing: still blocks


class ShelterSaveModel(unittest.TestCase):
    """Progress persists ONLY at a Shelter save to a game slot (>= 1); slot 0 = data000.bin never marks."""

    def _mk(self, tmp, **kw):
        j, sess = LineageGuard._sess(self, tmp, saved=(), save_aware=True, redeliver_weapons=True, **kw)
        self.saves, self.loads, self.sn = [], [], 0
        return j, sess

    def _poll(self, sess, boot="B1", bits=None, polls=3, chapters=(4,)):
        for _ in range(polls):
            self.sn += 1
            raw = dict(_raw(0, list(chapters)), **_block(boot, saves=list(self.saves), loads=list(self.loads)),
                       **(_units(self.sn, bits) if bits is not None else {}))
            sess._observe_save(raw, types.SimpleNamespace(boot_id=boot, sequence=self.sn))

    def _first_load(self, sess, slot=4):
        self.loads.append((1, time.time() - 100, slot))
        self._poll(sess, bits={H1: 0})

    def test_slot0_save_never_marks_shelter_save_marks_only_loaded_slot(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp)
            self._first_load(sess)
            _deliver(j, 0)
            self.saves.append((1, time.time() + 5, 0))                    # data000.bin: constantly rewritten
            self._poll(sess)
            self.assertEqual(_states(j), {0: "unsaved"})
            self.saves.append((2, time.time() + 6, 3))                    # a Shelter save, but of ANOTHER slot
            self._poll(sess)
            self.assertEqual(_states(j), {0: "unsaved"})
            self.saves.append((3, time.time() + 7, 4))                    # Shelter save of the loaded slot 4
            self._poll(sess)
            self.assertEqual(_states(j), {0: "saved"})
            self.assertEqual([r["save_slot"] for r in j.save_tracking_rows()], [4])
            j.close()

    def test_reload_without_shelter_save_redelivers_without_wrong_save(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._mk(tmp)
            self._first_load(sess)
            _deliver(j, 0)                                                # saved by a Shelter save below
            self.saves.append((1, time.time() + 5, 4))
            self._poll(sess, bits={H1: 0x80})
            _deliver(j, 1)                                                # weapon, received after the Shelter save
            self._poll(sess, bits={H1: 0x80})
            self.saves.append((2, time.time() + 6, 0))                    # slot-0 save: proves nothing
            self._poll(sess, bits={H1: 0x80})
            self.assertEqual(_states(j), {0: "saved", 1: "unsaved"})
            self.loads.append((2, time.time() + 10, 4))                   # title -> load slot 4 (no Shelter save)
            self._poll(sess, bits={H1: 0x80}, polls=SAVE_GUARD_SETTLE_POLLS + 2)
            # a rollback to the last Shelter save is no wrong save
            self.assertIsNone(sess._wrong_save)
            self.assertEqual(sess.counters["wrong_save_suspected"], 0)
            self.assertEqual(_states(j), {0: "saved", 1: "redeliver"})    # saved one is NOT redelivered
            self.assertEqual(j.redeliverable_receipts(), {1})
            # the redelivery lands, then another reload without saving: redelivered again (same-boot reload: no exhaustion)
            new = j.record_delivery_intent(1, ITEM)
            j.resolve_delivery(new, DeliveryState.DELIVERED)
            self._poll(sess, bits={H1: 0x80})
            self.loads.append((3, time.time() + 20, 4))
            self._poll(sess, bits={H1: 0x80}, polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertEqual(j.redeliverable_receipts(), {1})
            self.assertIsNone(sess._wrong_save)
            j.record_delivery_intent(1, ITEM)                             # claim works on the chain
            j.close()

    def test_genuinely_different_save_still_blocks(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._mk(tmp)
            self._first_load(sess)
            _deliver(j, 0)
            self.saves.append((1, time.time() + 5, 4))
            self._poll(sess, bits={H1: 0x80})
            self.assertEqual(_states(j), {0: "saved"})
            # another slot lacking the Shelter-saved delivery
            self.loads.append((2, time.time() + 10, 1))
            self._poll(sess, bits={H1: 0}, chapters=(4, 5, 6), polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            j.close()


    def test_auto_only_player_continue_after_quit_redelivers_only_post_autosave(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp)
            self._first_load(sess, slot=0)                                # Continue = Auto
            _deliver(j, 0)
            self.saves.append((1, time.time() + 5, 0))                    # Auto save holds receipt 0
            self._poll(sess)
            _deliver(j, 1)                                                # after the last Auto save, then quit
            self._poll(sess)
            self.assertEqual(j.slot_snapshot(0), {0})
            self.saves, self.loads = [], [(1, time.time() + 50, 0)]       # new boot, Continue again
            self._poll(sess, boot="B2", polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertEqual(j.redeliverable_receipts(), {1})             # 1 re-delivered, 0 not
            self.assertIsNone(sess._wrong_save)
            j.record_delivery_intent(1, ITEM)                             # exactly one claim
            self.assertEqual(j.redeliverable_receipts(), set())
            j.close()

    def test_cross_boot_load_of_manual_slot_and_post_load_autosave_race(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp)
            self._first_load(sess, slot=4)
            _deliver(j, 0)
            self.saves.append((1, time.time() + 5, 4))                    # Shelter save holds {0}
            self._poll(sess)
            _deliver(j, 1)
            self.saves.append((2, time.time() + 6, 0))                    # Auto holds {0, 1}
            self._poll(sess)
            self.assertEqual((j.slot_snapshot(4), j.slot_snapshot(0)), ({0}, {0, 1}))
            time.sleep(0.05)
            t_load = time.time()
            # boot 2: load slot 4; the post-load autosave (+2.5 s) is observed in the SAME poll as the load
            self.saves, self.loads = [], [(1, t_load, 4)]
            self.saves.append((1, t_load + 2.5, 0))
            self._poll(sess, boot="B2", polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertEqual(j.slot_snapshot(0), {0})                     # autosave must not claim the lost receipt
            self.assertEqual(j.redeliverable_receipts(), {1})
            self.assertIsNone(sess._wrong_save)
            time.sleep(0.05)
            new = j.record_delivery_intent(1, ITEM)                       # the re-delivery lands once
            j.resolve_delivery(new, DeliveryState.DELIVERED)
            self.assertEqual(j.redeliverable_receipts(), set())
            self.saves.append((2, time.time() + 10, 0))                   # later Auto save includes it again
            self._poll(sess, boot="B2")
            self.assertEqual(j.slot_snapshot(0), {0, 1})
            self.loads.append((2, time.time() + 20, 0))                   # Continue: nothing left to re-deliver
            self._poll(sess, boot="B2", polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertEqual(j.redeliverable_receipts(), set())
            j.close()

    def test_known_slot_snapshot_missing_unique_still_blocks(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "weapon_acquire"):
            j, sess = self._mk(tmp)
            self._first_load(sess)
            _deliver(j, 0)
            self.saves.append((1, time.time() + 5, 4))                    # slot 4 holds the weapon delivery
            self._poll(sess, bits={H1: 0x80})
            self.assertEqual(j.slot_snapshot(4), {0})
            self.loads.append((2, time.time() + 10, 4))                   # slot 4 now lacking it = another lineage
            self._poll(sess, bits={H1: 0}, chapters=(4, 5, 6), polls=SAVE_GUARD_SETTLE_POLLS + 2)
            self.assertTrue(sess._wrong_save.startswith("missing_saved:"))
            j.close()


if __name__ == "__main__":
    unittest.main()
