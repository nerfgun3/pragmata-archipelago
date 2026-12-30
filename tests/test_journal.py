"""Tests for :mod:`bridge.journal` (pure SQLite state; no network, no game).

Covers: duplicate ids at distinct receipt indices, full replay and gap detection, conflicting history failing closed,
pending vs server-confirmed checks, delivery intent becoming ambiguous across a crash, identity binding, and the
append-only quarantine record.

Run:  python -I -m unittest tests.test_journal -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sqlite3  # noqa: E402

from bridge.journal import (  # noqa: E402
    SUPPORTED_DELIVERY_ITEM_ID,
    AcceptedEventConflict,
    CheckState,
    DeliveryError,
    DeliveryState,
    Identity,
    IdentityConflict,
    Journal,
    JournalError,
    ReceiptConflict,
)


def _identity(**overrides) -> Identity:
    base = dict(
        schema_version=1,
        game="Pragmata Prototype",
        seed="SEED123",
        team=0,
        slot="Player1",
        save_attestation=None,
    )
    base.update(overrides)
    return Identity(**base)


class JournalTestBase(unittest.TestCase):
    def setUp(self) -> None:
        # ignore_cleanup_errors: on Windows WAL sidecar files (-wal/-shm) can
        # briefly keep the temp dir locked after close; don't fail teardown.
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._dir.name, "journal.sqlite3")
        self.journal = Journal(self.path)

    def tearDown(self) -> None:
        self.journal.close()
        self._dir.cleanup()


class TestIdentityBinding(JournalTestBase):
    def test_first_bind_writes_identity(self) -> None:
        ident = _identity()
        self.journal.bind_identity(ident)
        stored = self.journal.get_identity()
        self.assertIsNotNone(stored)
        self.assertEqual(stored.seed, "SEED123")
        self.assertEqual(stored.slot, "Player1")

    def test_rebind_same_identity_ok(self) -> None:
        self.journal.bind_identity(_identity())
        # Same key tuple: no error.
        self.journal.bind_identity(_identity())

    def test_rebind_different_seed_fails_closed(self) -> None:
        self.journal.bind_identity(_identity())
        with self.assertRaises(IdentityConflict):
            self.journal.bind_identity(_identity(seed="OTHER"))

    def test_rebind_different_slot_fails_closed(self) -> None:
        self.journal.bind_identity(_identity())
        with self.assertRaises(IdentityConflict):
            self.journal.bind_identity(_identity(slot="Player2"))

    def test_attestation_may_be_rearmed_without_rebind(self) -> None:
        self.journal.bind_identity(_identity(save_attestation="save-A"))
        # Same experiment, new attestation: allowed, returned updated.
        result = self.journal.bind_identity(_identity(save_attestation="save-B"))
        self.assertEqual(result.save_attestation, "save-B")
        self.assertEqual(self.journal.get_identity().save_attestation, "save-B")

    def test_identity_persists_across_reopen(self) -> None:
        self.journal.bind_identity(_identity())
        self.journal.close()
        reopened = Journal(self.path)
        try:
            with self.assertRaises(IdentityConflict):
                reopened.bind_identity(_identity(team=1))
        finally:
            reopened.close()


class TestReceipts(JournalTestBase):
    def test_record_single_receipt(self) -> None:
        self.assertTrue(self.journal.record_receipt(0, 9900001, 9900101, 1, 0))
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertEqual(self.journal.highest_receipt_index(), 0)

    def test_idempotent_replay_same_receipt(self) -> None:
        self.assertTrue(self.journal.record_receipt(0, 9900001, 9900101, 1, 0))
        # Same index + same payload: not newly recorded, no error.
        self.assertFalse(self.journal.record_receipt(0, 9900001, 9900101, 1, 0))
        self.assertEqual(self.journal.receipt_count(), 1)

    def test_conflict_same_index_different_item_fails_closed(self) -> None:
        self.journal.record_receipt(0, 9900001, 9900101, 1, 0)
        with self.assertRaises(ReceiptConflict):
            self.journal.record_receipt(0, 9900002, 9900101, 1, 0)

    def test_duplicate_item_at_distinct_indices_both_recorded(self) -> None:
        # The SAME item id at two different indices is legitimate (two grants).
        self.assertTrue(self.journal.record_receipt(0, 9900001, 9900101, 1, 0))
        self.assertTrue(self.journal.record_receipt(1, 9900001, 9900102, 1, 0))
        self.assertEqual(self.journal.receipt_count(), 2)

    def test_negative_index_rejected(self) -> None:
        with self.assertRaises(JournalError):
            self.journal.record_receipt(-1, 1, 1, 1, 0)

    def test_batch_records_contiguous(self) -> None:
        items = [
            (9900001, 9900101, 1, 0),
            (9900001, 9900102, 1, 0),
            (9900002, 9900103, 2, 1),
        ]
        newly = self.journal.record_receipt_batch(0, items)
        self.assertEqual(newly, 3)
        self.assertEqual(self.journal.highest_receipt_index(), 2)

    def test_batch_index0_full_replay_is_idempotent(self) -> None:
        items = [(9900001, 9900101, 1, 0), (9900002, 9900102, 1, 0)]
        self.assertEqual(self.journal.record_receipt_batch(0, items), 2)
        # Server re-sends the whole list from index 0 (reconnect replay).
        self.assertEqual(self.journal.record_receipt_batch(0, items), 0)
        self.assertEqual(self.journal.receipt_count(), 2)

    def test_batch_conflict_rolls_back_whole_batch(self) -> None:
        self.journal.record_receipt(0, 9900001, 9900101, 1, 0)
        # Batch at 0 where index 1 is new but index 0 conflicts -> whole batch
        # rolls back, so index 1 is NOT recorded.
        conflicting = [(9900002, 9900101, 1, 0), (9900003, 9900102, 1, 0)]
        with self.assertRaises(ReceiptConflict):
            self.journal.record_receipt_batch(0, conflicting)
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertIsNone(self._receipt_item_at(1))

    def test_missing_indices_detects_gaps(self) -> None:
        self.journal.record_receipt(0, 1, 10, 1, 0)
        self.journal.record_receipt(2, 3, 12, 1, 0)  # gap at index 1
        self.assertEqual(self.journal.missing_indices(3), [1])

    def test_missing_indices_none_when_contiguous(self) -> None:
        self.journal.record_receipt_batch(0, [(1, 1, 1, 0), (2, 2, 1, 0)])
        self.assertEqual(self.journal.missing_indices(2), [])

    def _receipt_item_at(self, index: int):
        for r in self.journal.iter_receipts():
            if r.index == index:
                return r
        return None


class TestChecks(JournalTestBase):
    def test_pending_then_confirmed(self) -> None:
        self.journal.mark_check_pending(9900101)
        self.assertEqual(self.journal.check_state(9900101), CheckState.PENDING)
        self.assertEqual(self.journal.pending_checks(), [9900101])
        self.journal.mark_check_confirmed(9900101)
        self.assertEqual(self.journal.check_state(9900101), CheckState.CONFIRMED)
        self.assertEqual(self.journal.pending_checks(), [])
        self.assertEqual(self.journal.confirmed_checks(), [9900101])

    def test_confirmed_not_downgraded_by_pending(self) -> None:
        self.journal.mark_check_confirmed(9900101)
        self.journal.mark_check_pending(9900101)  # must NOT downgrade
        self.assertEqual(self.journal.check_state(9900101), CheckState.CONFIRMED)

    def test_sync_confirmed_from_server_counts_newly(self) -> None:
        self.journal.mark_check_pending(9900101)
        moved = self.journal.sync_confirmed_from_server([9900101, 9900102])
        # 9900101 moved pending->confirmed, 9900102 inserted confirmed: 2 newly.
        self.assertEqual(moved, 2)
        self.assertEqual(
            set(self.journal.confirmed_checks()), {9900101, 9900102}
        )

    def test_sync_confirmed_idempotent(self) -> None:
        self.journal.sync_confirmed_from_server([9900101])
        self.assertEqual(self.journal.sync_confirmed_from_server([9900101]), 0)


class TestDeliveries(JournalTestBase):
    """Hardened durable receipt-bound delivery intent + resolution.

    ``record_delivery_intent`` is a fail-closed GATE, not grant authority: a
    row records only that the bridge *intends* to deliver the one supported AP
    item for a receipt the server already sent us. These tests therefore set up
    the real preconditions (a bound identity and a matching recorded receipt)
    instead of relying on the old permissive insert. The supported item id is
    reused from the reward contract via ``SUPPORTED_DELIVERY_ITEM_ID``.
    """

    #: Server list index used for the single supported receipt in these tests.
    IDX = 0

    def setUp(self) -> None:
        super().setUp()
        # Preconditions every valid intent needs: a bound identity and a receipt
        # at IDX carrying the supported item id (the server's authority that we
        # actually received it). record_receipt itself takes a positional
        # location/sender/flags; the values are arbitrary but fixed.
        self.journal.bind_identity(_identity())
        self.assertTrue(
            self.journal.record_receipt(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, 9900101, 1, 0
            )
        )

    # -- happy path + lifecycle -------------------------------------------

    def test_intent_then_ambiguous_on_restart(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
        # Simulate crash/reset: unresolved intents become ambiguous.
        n = self.journal.mark_unresolved_deliveries_ambiguous()
        self.assertEqual(n, 1)
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.AMBIGUOUS)
        self.assertTrue(self.journal.has_blocking_ambiguous_delivery())

    def test_resolved_intent_not_marked_ambiguous(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        n = self.journal.mark_unresolved_deliveries_ambiguous()
        self.assertEqual(n, 0)
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.DELIVERED)
        self.assertFalse(self.journal.has_blocking_ambiguous_delivery())

    def test_cannot_resolve_to_intent(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(JournalError):
            self.journal.resolve_delivery(did, DeliveryState.INTENT)
        # Still an open INTENT; nothing changed.
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)

    def test_ambiguous_persists_across_reopen(self) -> None:
        self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.mark_unresolved_deliveries_ambiguous()
        self.journal.close()
        reopened = Journal(self.path)
        try:
            # The ambiguous row is still there and still blocks retries.
            self.assertTrue(reopened.has_blocking_ambiguous_delivery())
        finally:
            reopened.close()

    # -- intent preconditions: identity & receipt -------------------------

    def test_intent_requires_bound_identity(self) -> None:
        # A journal with a receipt but NO identity must refuse.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "j.sqlite3")
            j = Journal(path)
            try:
                j.record_receipt(self.IDX, SUPPORTED_DELIVERY_ITEM_ID, 9900101, 1, 0)
                with self.assertRaises(DeliveryError):
                    j.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
                self.assertEqual(self._delivery_rows(j), [])
            finally:
                j.close()

    def test_corrupt_fractional_receipt_item_is_not_truncated(self) -> None:
        self.journal._conn.execute(
            "UPDATE receipts SET item_id = ? WHERE idx = ?",
            (SUPPORTED_DELIVERY_ITEM_ID + 0.5, self.IDX),
        )
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_resolution_string_is_rejected_without_attribute_error(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(did, "delivered")
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)

    def test_intent_missing_receipt_fails_closed(self) -> None:
        # Index 5 has no recorded receipt.
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(5, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_wrong_receipt_item_fails_closed(self) -> None:
        # A receipt exists at index 1 but holds a DIFFERENT item than requested.
        self.journal.record_receipt(1, 9900002, 9900102, 1, 0)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_unsupported_item_id_fails_closed(self) -> None:
        # Receipt at index 1 holds a non-supported id; requesting that id is
        # still refused because only SUPPORTED_DELIVERY_ITEM_ID is accepted.
        self.journal.record_receipt(1, 9900002, 9900102, 1, 0)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(1, 9900002)
        self.assertEqual(self._delivery_rows(self.journal), [])

    # -- strict integer / type validation ---------------------------------

    def test_intent_bool_receipt_idx_rejected(self) -> None:
        # bool is an int subclass; True must NOT become index 1.
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(True, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_float_receipt_idx_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(0.0, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_negative_receipt_idx_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(-1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_receipt_idx_above_sqlite_range_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(2 ** 63, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_bool_item_id_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, True)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_intent_float_item_id_rejected(self) -> None:
        # Even a float numerically equal to the supported id is refused.
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(
                self.IDX, float(SUPPORTED_DELIVERY_ITEM_ID)
            )
        self.assertEqual(self._delivery_rows(self.journal), [])

    # -- duplicate after EVERY terminal state ------------------------------

    def _resolve_fresh_intent_to(self, state: DeliveryState) -> int:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        if state is DeliveryState.AMBIGUOUS:
            # AMBIGUOUS is only reachable via the crash-recovery sweep.
            self.journal.mark_unresolved_deliveries_ambiguous()
        else:
            self.journal.resolve_delivery(did, state, "term")
        self.assertEqual(self.journal.delivery_state(did), state)
        return did

    def test_duplicate_after_delivered_fails_closed(self) -> None:
        self._resolve_fresh_intent_to(DeliveryState.DELIVERED)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_duplicate_after_failed_is_not_retried(self) -> None:
        # No automatic FAILED retry: a prior FAILED row blocks a new intent.
        self._resolve_fresh_intent_to(DeliveryState.FAILED)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_duplicate_after_ambiguous_fails_closed(self) -> None:
        self._resolve_fresh_intent_to(DeliveryState.AMBIGUOUS)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_duplicate_open_intent_fails_closed(self) -> None:
        self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    # -- global blocks across DIFFERENT receipts ---------------------------

    def test_open_intent_blocks_other_receipt(self) -> None:
        # An unresolved INTENT for one receipt blocks a brand-new intent for a
        # DIFFERENT, otherwise-valid receipt.
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, 9900102, 1, 0)
        self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_ambiguous_blocks_other_receipt(self) -> None:
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, 9900102, 1, 0)
        self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.mark_unresolved_deliveries_ambiguous()
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_delivered_on_other_receipt_does_not_block(self) -> None:
        # A terminal DELIVERED on a DIFFERENT receipt does NOT block a new, valid
        # intent (only INTENT/AMBIGUOUS are global blocks; the per-receipt rule
        # only guards the SAME receipt).
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, 9900102, 1, 0)
        did2 = self.journal.record_delivery_intent(1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self.journal.delivery_state(did2), DeliveryState.INTENT)
        self.assertEqual(len(self._delivery_rows(self.journal)), 2)

    # -- resolve_delivery guards ------------------------------------------

    def test_resolve_unknown_id_fails_closed(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(999999, DeliveryState.DELIVERED, "x")
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_resolve_terminal_rewrite_refused(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "first")
        # Second resolve of a terminal row must raise and change nothing.
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(did, DeliveryState.FAILED, "second")
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.DELIVERED)
        self.assertEqual(self._detail_of(self.journal, did), "first")

    def test_resolve_ambiguous_is_terminal(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.mark_unresolved_deliveries_ambiguous()
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.AMBIGUOUS)
        # AMBIGUOUS cannot be rewritten to DELIVERED (no "recovery to success").
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "recovered")
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.AMBIGUOUS)

    def test_resolve_rejects_bad_detail_type(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(did, DeliveryState.DELIVERED, detail=123)
        # Untouched: still an open INTENT.
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)

    def test_resolve_rejects_bool_id(self) -> None:
        self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(True, DeliveryState.DELIVERED)

    def test_resolve_only_changes_target_row(self) -> None:
        # Two receipts, resolve the first; the second's INTENT is untouched.
        did1 = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.resolve_delivery(did1, DeliveryState.FAILED, "f")
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, 9900102, 1, 0)
        did2 = self.journal.record_delivery_intent(1, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self.journal.delivery_state(did1), DeliveryState.FAILED)
        self.assertEqual(self.journal.delivery_state(did2), DeliveryState.INTENT)

    # -- durability across reopen -----------------------------------------

    def test_delivered_blocks_duplicate_after_reopen(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        self.journal.close()
        reopened = Journal(self.path)
        try:
            self.assertEqual(reopened.delivery_state(did), DeliveryState.DELIVERED)
            # The durable per-receipt row still blocks a fresh intent.
            with self.assertRaises(DeliveryError):
                reopened.record_delivery_intent(
                    self.IDX, SUPPORTED_DELIVERY_ITEM_ID
                )
            self.assertEqual(len(self._delivery_rows(reopened)), 1)
        finally:
            reopened.close()

    # -- concurrency: two connections race the same receipt ----------------

    def test_two_connections_racing_same_receipt_one_row(self) -> None:
        # Open a SECOND independent connection to the same file. Both attempt an
        # intent for the same receipt; BEGIN IMMEDIATE serialises them, so one
        # succeeds and the other fails the per-receipt check -> exactly one row.
        other = Journal(self.path)
        try:
            did = self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID
            )
            self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
            with self.assertRaises(DeliveryError):
                other.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
            # Count via a third read; both connections agree on one row.
            self.assertEqual(len(self._delivery_rows(self.journal)), 1)
            self.assertEqual(len(self._delivery_rows(other)), 1)
        finally:
            other.close()

    # -- transaction rollback ---------------------------------------------

    def test_failed_intent_leaves_no_row_and_no_lingering_tx(self) -> None:
        # A rejected intent must roll back cleanly: no row, and the connection is
        # usable for a subsequent VALID intent (no lingering open transaction).
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(5, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), [])
        # The connection still works: a valid intent now succeeds.
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)

    def test_resolve_failure_rolls_back_and_connection_usable(self) -> None:
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(999999, DeliveryState.DELIVERED)
        # Original INTENT intact; the handle still resolves the real row.
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.DELIVERED)

    # -- legacy / corrupt existing rows fail closed, untouched -------------

    def test_legacy_duplicate_receipt_rows_block_and_are_untouched(self) -> None:
        # Two pre-existing DELIVERED rows for the SAME receipt (a legacy/foreign
        # writer the hardened API would never create). A new intent must fail
        # closed on the per-receipt check and leave BOTH rows exactly as they
        # were.
        self._insert_raw_delivery(self.journal, self.IDX, DeliveryState.DELIVERED.value)
        self._insert_raw_delivery(self.journal, self.IDX, DeliveryState.DELIVERED.value)
        before = self._delivery_rows(self.journal)
        self.assertEqual(len(before), 2)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), before)

    def test_unknown_state_row_blocks_new_intent(self) -> None:
        # A row with a state string the enum does not know (corruption / a future
        # writer) must block conservatively on a DIFFERENT receipt and stay put.
        self._insert_raw_delivery(self.journal, 7, "weird-state")
        before = self._delivery_rows(self.journal)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self.assertEqual(self._delivery_rows(self.journal), before)

    def test_resolve_unknown_state_row_fails_closed(self) -> None:
        # Resolving a row whose stored state is corrupt must raise and not write.
        self._insert_raw_delivery(self.journal, 7, "weird-state")
        bad_id = self._delivery_rows(self.journal)[0]["delivery_id"]
        before = self._delivery_rows(self.journal)
        with self.assertRaises(DeliveryError):
            self.journal.resolve_delivery(bad_id, DeliveryState.DELIVERED, "x")
        self.assertEqual(self._delivery_rows(self.journal), before)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _delivery_rows(journal: Journal) -> list:
        return [
            dict(r)
            for r in journal._conn.execute(
                "SELECT delivery_id, receipt_idx, item_id, state, detail "
                "FROM deliveries ORDER BY delivery_id"
            )
        ]

    @staticmethod
    def _detail_of(journal: Journal, delivery_id: int):
        row = journal._conn.execute(
            "SELECT detail FROM deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
        return None if row is None else row["detail"]

    @staticmethod
    def _insert_raw_delivery(journal: Journal, receipt_idx: int, state: str) -> None:
        # Bypass the hardened API to plant a legacy/corrupt row directly, the way
        # a foreign or older writer might have. Uses its own transaction.
        journal._conn.execute("BEGIN IMMEDIATE")
        journal._conn.execute(
            "INSERT INTO deliveries (receipt_idx, item_id, state, intent_at) "
            "VALUES (?, ?, ?, ?)",
            (receipt_idx, SUPPORTED_DELIVERY_ITEM_ID, state, 1.0),
        )
        journal._conn.execute("COMMIT")


class TestQuarantine(JournalTestBase):
    def test_quarantine_appends(self) -> None:
        self.assertEqual(self.journal.quarantine_count(), 0)
        rid = self.journal.quarantine("unknown_item_id", "item 42 unknown")
        self.assertGreater(rid, 0)
        self.assertEqual(self.journal.quarantine_count(), 1)
        entries = self.journal.quarantine_entries()
        self.assertEqual(entries[0]["kind"], "unknown_item_id")
        self.assertIn("42", entries[0]["detail"])

    def test_quarantine_persists_across_reopen(self) -> None:
        self.journal.quarantine("inventory_without_journal", "detail")
        self.journal.close()
        reopened = Journal(self.path)
        try:
            self.assertEqual(reopened.quarantine_count(), 1)
        finally:
            reopened.close()


class TestMissingHistoryQuarantine(JournalTestBase):
    """The corrected quarantine condition: a FRESH journal + server history.

    A nonempty in-game inventory is NOT the trigger (vanilla saves have one);
    the trigger is 'our durable journal was missing/empty yet the server
    replayed a received-items history', which means delivery state was lost.
    """

    def test_fresh_flag_true_for_new_file(self) -> None:
        self.assertTrue(self.journal.created_fresh)

    def test_fresh_flag_false_after_reopen(self) -> None:
        self.journal.close()
        reopened = Journal(self.path)
        try:
            self.assertFalse(reopened.created_fresh)
        finally:
            reopened.close()

    def test_quarantine_records_missing_history(self) -> None:
        # Simulate the condition the entry point detects: fresh journal that
        # then receives a replayed history.
        self.assertTrue(self.journal.created_fresh)
        self.journal.record_receipt(0, 9900001, 9900101, 1, 0)
        if self.journal.created_fresh and self.journal.highest_receipt_index() >= 0:
            self.journal.quarantine("missing_journal_with_server_history", "lost state")
        self.assertEqual(self.journal.quarantine_count(), 1)
        self.assertEqual(
            self.journal.quarantine_entries()[0]["kind"],
            "missing_journal_with_server_history",
        )


class TestAcquisitionBinding(JournalTestBase):
    """Durable acquisition authorization binding on accepted events.

    The binding is persisted in the SAME transaction as the accepted event + its
    pending check, BEFORE any send, and is what a later live reconnect gates its
    resend on. A legacy acceptance (no binding) keeps NULL and is never silently
    upgraded. A binding requested against a schema that cannot store it fails
    closed and rolls back the whole acceptance.
    """

    def test_accept_persists_binding_and_pending_in_one_commit(self) -> None:
        newly = self.journal.accept_event_and_mark_pending(
            "evt-1", 9900101, item_id=1984889503,
            detail="live accept", acq_binding='{"v":1,"attestation":"op-A"}',
        )
        self.assertTrue(newly)
        # Binding is durable and readable; pending check exists in same state.
        self.assertEqual(
            self.journal.acquisition_binding("evt-1"), '{"v":1,"attestation":"op-A"}'
        )
        ev = self.journal.accepted_event("evt-1")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.acq_binding, '{"v":1,"attestation":"op-A"}')
        self.assertEqual(self.journal.pending_checks(), [9900101])

    def test_binding_survives_reopen(self) -> None:
        self.journal.accept_event_and_mark_pending(
            "evt-1", 9900101, acq_binding="BIND")
        self.journal.close()
        reopened = Journal(self.path)
        try:
            self.assertEqual(reopened.acquisition_binding("evt-1"), "BIND")
            # iter_accepted_events also surfaces it.
            events = list(reopened.iter_accepted_events())
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].acq_binding, "BIND")
        finally:
            reopened.close()

    def test_legacy_acceptance_has_null_binding(self) -> None:
        # No binding supplied: stored as NULL ("legacy / no durable authority").
        self.journal.accept_event_and_mark_pending("evt-legacy", 9900101)
        self.assertIsNone(self.journal.acquisition_binding("evt-legacy"))
        self.assertTrue(self.journal.is_event_accepted("evt-legacy"))

    def test_idempotent_replay_does_not_change_binding(self) -> None:
        self.journal.accept_event_and_mark_pending(
            "evt-1", 9900101, acq_binding="BIND-1")
        # Same (event_key, location): idempotent no-op; binding unchanged.
        again = self.journal.accept_event_and_mark_pending(
            "evt-1", 9900101, acq_binding="BIND-2-IGNORED")
        self.assertFalse(again)
        self.assertEqual(self.journal.acquisition_binding("evt-1"), "BIND-1")

    def test_conflict_different_location_still_fails_closed(self) -> None:
        self.journal.accept_event_and_mark_pending(
            "evt-1", 9900101, acq_binding="BIND")
        with self.assertRaises(AcceptedEventConflict):
            self.journal.accept_event_and_mark_pending(
                "evt-1", 9900102, acq_binding="BIND")

    def test_binding_request_on_legacy_schema_fails_closed_and_rolls_back(self) -> None:
        # Build a journal whose accepted_events table predates the binding column,
        # then reopen it (the migration will ADD the column). To exercise the
        # fail-closed path we instead simulate a DB that cannot gain the column by
        # dropping _has_acq_binding to False on a live handle: a binding request
        # must raise and persist NOTHING (no accepted event, no pending check).
        self.journal._has_acq_binding = False  # type: ignore[attr-defined]
        with self.assertRaises(JournalError):
            self.journal.accept_event_and_mark_pending(
                "evt-x", 9900101, acq_binding="BIND")
        # Rolled back: the read used _has_acq_binding False, so restore it to read.
        self.journal._has_acq_binding = True  # type: ignore[attr-defined]
        self.assertFalse(self.journal.is_event_accepted("evt-x"))
        self.assertEqual(self.journal.pending_checks(), [])

    def test_no_binding_on_legacy_schema_still_works(self) -> None:
        # A DB without the binding column (and no binding requested) still records
        # a plain legacy acceptance using the original column set.
        self.journal._has_acq_binding = False  # type: ignore[attr-defined]
        newly = self.journal.accept_event_and_mark_pending("evt-legacy2", 9900101)
        self.assertTrue(newly)
        self.assertTrue(self.journal.is_event_accepted("evt-legacy2"))
        self.assertEqual(self.journal.pending_checks(), [9900101])
        # acquisition_binding reports None under the legacy schema.
        self.assertIsNone(self.journal.acquisition_binding("evt-legacy2"))

    def test_migration_adds_column_to_preexisting_table(self) -> None:
        # Simulate a journal file whose accepted_events table was created WITHOUT
        # the acq_binding column (the real pre-fix schema), then open it with the
        # current Journal: the idempotent migration must add the column and leave
        # any pre-existing row's binding NULL (no backfill / no fabrication).
        legacy_path = os.path.join(self._dir.name, "legacy.sqlite3")
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta (key, value) VALUES ('schema_version', '1');
            CREATE TABLE accepted_events (
                event_key TEXT PRIMARY KEY, location_id INTEGER NOT NULL,
                item_id INTEGER, detail TEXT, accepted_at REAL NOT NULL);
            INSERT INTO accepted_events
                (event_key, location_id, item_id, detail, accepted_at)
                VALUES ('old-evt', 9900101, 1984889503, 'pre-fix', 1.0);
            CREATE TABLE checks (location_id INTEGER PRIMARY KEY, state TEXT NOT NULL,
                first_seen REAL NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO checks (location_id, state, first_seen, updated_at)
                VALUES (9900101, 'pending', 1.0, 1.0);
            """
        )
        conn.commit()
        conn.close()

        j = Journal(legacy_path)
        try:
            # Column now exists; the pre-existing row's binding is NULL (legacy).
            cols = {r[1] for r in j._conn.execute("PRAGMA table_info(accepted_events)")}
            self.assertIn("acq_binding", cols)
            self.assertIsNone(j.acquisition_binding("old-evt"))
            self.assertTrue(j.is_event_accepted("old-evt"))
            # Row data is otherwise untouched (no fabricated confirmation).
            self.assertEqual(j.accepted_event("old-evt").item_id, 1984889503)
            self.assertEqual(j.pending_checks(), [9900101])
            # A NEW binding can be written post-migration.
            j.accept_event_and_mark_pending(
                "new-evt", 9900102, acq_binding="NEW-BIND")
            self.assertEqual(j.acquisition_binding("new-evt"), "NEW-BIND")
        finally:
            j.close()


class TestSummary(JournalTestBase):
    def test_summary_json_is_secret_free_and_complete(self) -> None:
        self.journal.bind_identity(_identity(save_attestation="secret-token"))
        self.journal.record_receipt(0, 9900001, 9900101, 1, 0)
        self.journal.mark_check_pending(9900101)
        blob = self.journal.summary_json()
        # Attestation / password-like tokens must not leak into the summary.
        self.assertNotIn("secret-token", blob)
        summary = self.journal.summary()
        self.assertEqual(summary["receipts"], 1)
        self.assertEqual(summary["pending_checks"], 1)
        self.assertIn("quarantined", summary)


if __name__ == "__main__":
    unittest.main()
