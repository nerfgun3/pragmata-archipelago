"""test_grant_binding.py -- offline tests for the optional delivery-grant binding.

The binding lives in the same ``deliveries`` row and transaction as the INTENT. It exists only after an explicit
``init_grant_binding`` call, so a plain journal and its existing rows stay unbound and non-authorizing.
``Journal.read_validated_grant_for_publication`` is the single fail-closed read API. Every database is a fresh
``:memory:`` journal or temp file; nothing touches the game, the server or a real save.

Run:  python -I -m unittest discover -s tests -p test_grant_binding.py
"""

from __future__ import annotations

import dataclasses
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.allocation_attempts import AttemptBinding  # noqa: E402
from bridge.grant_binding import (  # noqa: E402
    GRANT_BINDING_PURPOSE,
    GRANT_BINDING_SCHEME,
    GrantBinding,
    GrantBindingError,
    build_grant_binding,
    validate_grant_binding,
    validate_grant_binding_segment,
)
from bridge.journal import (  # noqa: E402
    DeliveryError,
    DeliveryState,
    GrantBindingStateError,
    Identity,
    Journal,
    JournalError,
    SUPPORTED_DELIVERY_ITEM_ID,
    ValidatedGrant,
    grant_binding_initialized,
    init_grant_binding,
)
from bridge.run_envelope import build_run_envelope  # noqa: E402
from bridge.grant_descriptors import GRANT_DESCRIPTOR  # noqa: E402
from bridge.receipt_snapshot import ReceiptSnapshot  # noqa: E402

GAME = "Pragmata Prototype"
LOC = 5000
SND = 2
FLAGS = 0


def make_identity(save_attestation="disposable-save-A", *, seed="SEED-123",
                  team=0, slot="P1", schema_version=1) -> Identity:
    return Identity(
        schema_version=schema_version, game=GAME, seed=seed, team=team, slot=slot,
        save_attestation=save_attestation,
    )


def make_attempt_binding(*, operator_attestation="op-assertion",
                         run_label="run/seed-123", runner_id="runner-1",
                         runner_token="tok-1", build_id="build-xyz",
                         seed="SEED-123", team="0", slot="P1",
                         exe_sha256="exe-hash", loader_sha256="loader-hash",
                         code_pointer_hex="0xdeadbeef") -> AttemptBinding:
    rt = build_run_envelope(
        run_label, runner_id, runner_token, build_id)
    return AttemptBinding(
        operator_attestation=operator_attestation, run_token=rt, seed=seed,
        team=team, slot=slot, exe_sha256=exe_sha256, loader_sha256=loader_sha256,
        code_pointer_hex=code_pointer_hex,
    )


def make_snapshot(*, receipt_idx=0, item_id=SUPPORTED_DELIVERY_ITEM_ID, location_id=LOC,
                  sender_player=SND, flags=FLAGS, identity: Identity | None = None
                  ) -> ReceiptSnapshot:
    ident = identity if identity is not None else make_identity()
    return ReceiptSnapshot(
        receipt_idx=receipt_idx, item_id=item_id, location_id=location_id,
        sender_player=sender_player, flags=flags,
        schema_version=ident.schema_version, game=ident.game, seed=ident.seed,
        team=ident.team, slot=ident.slot, save_attestation=ident.save_attestation,
    )


def make_grant_binding(*, receipt_idx=0, identity: Identity | None = None,
                       item_id=SUPPORTED_DELIVERY_ITEM_ID, location_id=LOC,
                       sender_player=SND, flags=FLAGS,
                       attempt_binding: AttemptBinding | None = None,
                       operator_authorization_ref="AUTH-REF-0001") -> GrantBinding:
    snap = make_snapshot(
        receipt_idx=receipt_idx, item_id=item_id, location_id=location_id,
        sender_player=sender_player, flags=flags, identity=identity)
    # When no explicit attempt binding is supplied, derive its seed/team/slot from
    # the snapshot's identity so the binding is INTERNALLY CONSISTENT (a real caller's
    # run/runner/build binding always names the same experiment as the snapshot). The
    # canonical factory refuses a binding whose attempt identity contradicts the
    # snapshot, so a helper that always built SEED-123/0/P1 would wrongly fail the
    # "binding against a DIFFERENT identity than the journal" cases (where the whole
    # binding -- snapshot AND attempt -- carries the other identity and the journal's
    # live-identity drift check is what must refuse).
    ident = identity if identity is not None else make_identity()
    ab = attempt_binding if attempt_binding is not None else make_attempt_binding(
        seed=ident.seed, team=str(ident.team), slot=ident.slot)
    return build_grant_binding(
        snap, ab, operator_authorization_ref=operator_authorization_ref)


_NO_SNAPSHOT_OVERRIDE = object()


def raw_grant_binding(*, receipt_idx=0, identity: Identity | None = None,
                      attempt_binding: AttemptBinding | None = None,
                      operator_authorization_ref="AUTH-REF-0001",
                      descriptor=GRANT_DESCRIPTOR,
                      snapshot=_NO_SNAPSHOT_OVERRIDE) -> GrantBinding:
    """Build a GrantBinding via the DATACLASS CONSTRUCTOR directly (NO validation).

    This is the exact bypass the repair closes: the frozen dataclass performs no
    validation, so a caller can embed an invalid AttemptBinding / auth ref / variant
    descriptor / contradictory identity / a MALFORMED-or-None snapshot / a
    non-descriptor object. Tests use this to assert the ingestion and read paths
    re-validate and fail closed. The default attempt binding is the one valid default
    (so a test can corrupt exactly ONE field and attribute the refusal to it).

    ``snapshot`` (when given, including ``None`` or a ``dataclasses.replace``-poisoned
    ReceiptSnapshot) overrides the default built snapshot verbatim, so a test can
    plant a bool/integral-float/out-of-domain snapshot field or a missing snapshot.
    """
    if snapshot is _NO_SNAPSHOT_OVERRIDE:
        snapshot = make_snapshot(receipt_idx=receipt_idx, identity=identity)
    ab = attempt_binding if attempt_binding is not None else make_attempt_binding()
    return GrantBinding(
        snapshot=snapshot, attempt_binding=ab,
        operator_authorization_ref=operator_authorization_ref, descriptor=descriptor)


class GrantBindingTestBase(unittest.TestCase):
    """A fresh extended, bound journal with a single supported receipt at idx 0."""

    IDX = 0

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._dir.name, "journal.sqlite3")
        self.journal = Journal(self.path)
        self.identity = make_identity()
        self.journal.bind_identity(self.identity)
        self.journal.record_receipt(self.IDX, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
        init_grant_binding(self.journal)

    def tearDown(self) -> None:
        self.journal.close()
        self._dir.cleanup()

    # -- helpers --

    @staticmethod
    def _delivery_rows(journal: Journal) -> list:
        return [
            dict(r)
            for r in journal._conn.execute(
                "SELECT delivery_id, receipt_idx, item_id, state, grant_bound "
                "FROM deliveries ORDER BY delivery_id"
            )
        ]

    @staticmethod
    def _raw_update(journal: Journal, sql: str, params: tuple) -> None:
        journal._conn.execute("BEGIN IMMEDIATE")
        journal._conn.execute(sql, params)
        journal._conn.execute("COMMIT")


# ===========================================================================
# 1. Explicit extension initialization + plain-journal refusal.
# ===========================================================================


class ExtensionInitTests(unittest.TestCase):

    def test_plain_journal_has_no_extension(self) -> None:
        j = Journal(":memory:")
        try:
            self.assertFalse(j.grant_binding_enabled)
            self.assertFalse(grant_binding_initialized(j))
        finally:
            j.close()

    def test_default_schema_has_no_gb_columns(self) -> None:
        j = Journal(":memory:")
        try:
            cols = {r[1] for r in j._conn.execute("PRAGMA table_info(deliveries)")}
            self.assertNotIn("grant_bound", cols)
            self.assertNotIn("gb_binding_segment", cols)
        finally:
            j.close()

    def test_explicit_init_adds_columns_and_is_idempotent(self) -> None:
        j = Journal(":memory:")
        try:
            init_grant_binding(j)
            self.assertTrue(j.grant_binding_enabled)
            cols = {r[1] for r in j._conn.execute("PRAGMA table_info(deliveries)")}
            self.assertIn("grant_bound", cols)
            self.assertIn("gb_binding_segment", cols)
            # Idempotent: a second call is a no-op and stays enabled.
            init_grant_binding(j)
            self.assertTrue(j.grant_binding_enabled)
        finally:
            j.close()

    def test_binding_against_plain_journal_refused_and_writes_nothing(self) -> None:
        j = Journal(":memory:")
        try:
            j.bind_identity(make_identity())
            j.record_receipt(0, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
            with self.assertRaises(GrantBindingStateError):
                j.record_delivery_intent(
                    0, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
            rows = list(j._conn.execute("SELECT COUNT(*) AS c FROM deliveries"))
            self.assertEqual(rows[0]["c"], 0)
        finally:
            j.close()

    def test_read_api_on_plain_journal_refused(self) -> None:
        j = Journal(":memory:")
        try:
            with self.assertRaises(GrantBindingStateError):
                j.read_validated_grant_for_publication(1)
        finally:
            j.close()

    def test_extension_persists_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "j.sqlite3")
            j = Journal(path)
            init_grant_binding(j)
            j.close()
            reopened = Journal(path)
            try:
                # Detected (not re-added) on reopen.
                self.assertTrue(reopened.grant_binding_enabled)
            finally:
                reopened.close()


# ===========================================================================
# 2. Existing live rows stay NON-authorizing after a later init.
# ===========================================================================


class ExistingRowsStayNonAuthorizingTests(unittest.TestCase):

    def test_preexisting_unbound_row_is_nonauthorizing_after_init(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "j.sqlite3")
            j = Journal(path)
            try:
                j.bind_identity(make_identity())
                j.record_receipt(0, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
                # Row recorded BEFORE the extension exists.
                did = j.record_delivery_intent(0, SUPPORTED_DELIVERY_ITEM_ID)
                init_grant_binding(j)  # add columns AFTER the row exists
                # DEFAULT 0 -> explicitly unbound / non-authorizing.
                row = j._conn.execute(
                    "SELECT grant_bound FROM deliveries WHERE delivery_id = ?", (did,)
                ).fetchone()
                self.assertEqual(row["grant_bound"], 0)
                self.assertFalse(j.is_delivery_grant_bound(did))
                with self.assertRaises(GrantBindingStateError):
                    j.read_validated_grant_for_publication(did)
            finally:
                j.close()

    def test_unbound_intent_is_not_grant_bound_on_extended_journal(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "j.sqlite3")
            j = Journal(path)
            try:
                init_grant_binding(j)
                j.bind_identity(make_identity())
                j.record_receipt(0, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
                did = j.record_delivery_intent(0, SUPPORTED_DELIVERY_ITEM_ID)
                self.assertFalse(j.is_delivery_grant_bound(did))
                with self.assertRaises(GrantBindingStateError):
                    j.read_validated_grant_for_publication(did)
            finally:
                j.close()


# ===========================================================================
# 3. Valid bind + read-back; non-authorization + distinct reference/assertion.
# ===========================================================================


class ValidBindAndReadTests(GrantBindingTestBase):

    def test_bind_then_read_back_succeeds(self) -> None:
        gb = make_grant_binding()
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertTrue(self.journal.is_delivery_grant_bound(did))
        vg = self.journal.read_validated_grant_for_publication(did)
        self.assertIsInstance(vg, ValidatedGrant)
        self.assertEqual(vg.delivery_id, did)
        self.assertEqual(vg.receipt_idx, self.IDX)
        self.assertEqual(vg.binding.binding_segment(), gb.binding_segment())

    def test_validated_grant_is_never_native_authority(self) -> None:
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        vg = self.journal.read_validated_grant_for_publication(did)
        # The whole point: preparation, never authority. Hard-wired False.
        self.assertFalse(vg.is_native_authority)
        self.assertFalse(vg.authorizes_native_publication)
        self.assertTrue(vg.preparation_only)

    def test_authorization_reference_is_distinct_from_assertion_and_authority(self) -> None:
        # The authorization REFERENCE and the operator ASSERTION are DISTINCT strings
        # surfaced separately; NEITHER is validated native authority.
        ab = make_attempt_binding(operator_attestation="THE-ASSERTION")
        gb = make_grant_binding(
            attempt_binding=ab, operator_authorization_ref="THE-AUTH-REFERENCE")
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        vg = self.journal.read_validated_grant_for_publication(did)
        self.assertEqual(vg.operator_assertion, "THE-ASSERTION")
        self.assertEqual(vg.operator_authorization_ref, "THE-AUTH-REFERENCE")
        self.assertNotEqual(vg.operator_assertion, vg.operator_authorization_ref)
        # A reference/assertion present does NOT flip the authority invariants.
        self.assertFalse(vg.is_native_authority)
        self.assertFalse(vg.authorizes_native_publication)

    def test_binding_row_persists_and_reads_across_reopen(self) -> None:
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.journal.close()
        reopened = Journal(self.path)
        try:
            self.assertTrue(reopened.grant_binding_enabled)
            self.assertTrue(reopened.is_delivery_grant_bound(did))
            vg = reopened.read_validated_grant_for_publication(did)
            self.assertEqual(vg.delivery_id, did)
            self.assertFalse(vg.authorizes_native_publication)
        finally:
            reopened.close()

    def test_advisory_attestation_none_is_accepted_and_roundtrips(self) -> None:
        # A journal with NO attestation armed; a binding built against it (None
        # attestation) is a legitimate value and round-trips.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "j.sqlite3")
            j = Journal(path)
            try:
                ident = make_identity(save_attestation=None)
                j.bind_identity(ident)
                j.record_receipt(0, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
                init_grant_binding(j)
                gb = make_grant_binding(identity=ident)
                did = j.record_delivery_intent(
                    0, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
                vg = j.read_validated_grant_for_publication(did)
                self.assertIsNone(vg.binding.snapshot.save_attestation)
            finally:
                j.close()


# ===========================================================================
# 4. Atomic rollback: every refusal leaves the deliveries table unchanged.
# ===========================================================================


class AtomicRollbackTests(GrantBindingTestBase):

    def test_receipt_tuple_mismatch_writes_nothing(self) -> None:
        # Binding's receipt tuple (wrong location) disagrees with the live receipt.
        gb = make_grant_binding(location_id=9999)
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_identity_drift_writes_nothing(self) -> None:
        # Binding built against a DIFFERENT seed than the journal's bound identity.
        other = make_identity(seed="OTHER-SEED")
        gb = make_grant_binding(identity=other)
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_attestation_drift_writes_nothing(self) -> None:
        # Advisory attestation differs from the journal's current identity.
        other = make_identity(save_attestation="disposable-save-DIFFERENT")
        gb = make_grant_binding(identity=other)
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_connection_usable_after_binding_refusal(self) -> None:
        # A rejected bound intent rolls back cleanly; a subsequent VALID bound
        # intent on the same receipt then succeeds (no lingering transaction).
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=make_grant_binding(location_id=1))
        self.assertEqual(self._delivery_rows(self.journal), [])
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)


# ===========================================================================
# 5. Constructed-object bypass: a binding naming a DIFFERENT receipt.
# ===========================================================================


class ConstructedObjectBypassTests(GrantBindingTestBase):

    def test_binding_for_different_receipt_index_refused(self) -> None:
        # A GrantBinding whose snapshot names receipt 1 cannot be attached to an
        # intent for receipt 0 -- the shape gate refuses before the lock.
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
        gb_for_1 = make_grant_binding(receipt_idx=1)
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb_for_1)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_non_grantbinding_object_refused(self) -> None:
        # A duck-typed stand-in with the right attributes is NOT a GrantBinding.
        class FakeBinding:
            class _Snap:
                receipt_idx = 0
            snapshot = _Snap()

        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=FakeBinding())
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_wrong_item_receipt_refused_before_binding(self) -> None:
        # A receipt at idx 2 holds a different item; the ordinary item/receipt gate
        # still fires (the binding never masks the base preconditions). The binding's
        # own snapshot carries the SUPPORTED item (the canonical factory pins item to
        # the one supported AP id); the refusal comes from the live receipt at idx 2
        # holding 9900002 != the requested SUPPORTED_DELIVERY_ITEM_ID, before the
        # binding's live-receipt match check runs.
        self.journal.record_receipt(2, 9900002, LOC, SND, FLAGS)
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(
                2, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=make_grant_binding(receipt_idx=2))
        self.assertEqual(self._delivery_rows(self.journal), [])


# ===========================================================================
# 6. Durable-content tamper / corruption / partiality fail closed on read.
# ===========================================================================


class DurableContentFailClosedTests(GrantBindingTestBase):

    def _bind_one(self) -> int:
        return self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())

    def test_null_required_cell_is_partial_and_refused(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_run_token = NULL WHERE delivery_id = ?", (did,))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_corrupt_real_cell_type_refused(self) -> None:
        did = self._bind_one()
        # A genuinely non-integral REAL where an INTEGER receipt cell is expected.
        # (An INTEGRAL float like 9900001.0 is coerced to an int by SQLite's
        # INTEGER affinity and round-trips cleanly; a .5 value stays REAL and must
        # be refused by the strict int reader, never coerced.)
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_receipt_item_id = ? WHERE delivery_id = ?",
            (9900001.5, did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_corrupt_text_cell_type_refused(self) -> None:
        did = self._bind_one()
        # A non-numeric TEXT where an INTEGER identity cell is expected stays TEXT
        # (no affinity coercion) and must be refused by the strict int reader.
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_identity_team = ? WHERE delivery_id = ?",
            ("not-a-number", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_tampered_descriptor_segment_refused(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_descriptor_segment = ? WHERE delivery_id = ?",
            ("pragmata.grantdesc.v1|ap=9900001|TAMPERED", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_forged_binding_segment_refused(self) -> None:
        # A syntactically-plausible but non-matching whole segment (does not encode
        # the row's own binding) is refused by the re-derivation check.
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_binding_segment = ? WHERE delivery_id = ?",
            (GRANT_BINDING_SCHEME + "|forged", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_foreign_scheme_segment_refused(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_binding_segment = ? WHERE delivery_id = ?",
            ("some.other.scheme|x", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_malformed_stored_binding_field_refused(self) -> None:
        # An empty run_token string is a malformed AttemptBinding (reconstruction
        # fails validation) -- refused, not coerced.
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_run_token = ? WHERE delivery_id = ?", ("", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_live_receipt_tuple_drift_refused_on_read(self) -> None:
        # Mutate the live receipt row after binding; the stored snapshot no longer
        # matches the live receipt -> read refuses (drift), row untouched.
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE receipts SET location_id = ? WHERE idx = ?", (7777, self.IDX))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_live_identity_attestation_drift_refused_on_read(self) -> None:
        # Re-arm the advisory attestation after binding; the immutable binding's
        # attestation no longer matches the live identity -> read refuses.
        did = self._bind_one()
        self.journal.bind_identity(make_identity(save_attestation="RE-ARMED-B"))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)


# ===========================================================================
# 7. grant_bound flag bypass (schema/type, bool/float).
# ===========================================================================


class GrantBoundFlagBypassTests(GrantBindingTestBase):

    def _plant_unbound_then_force_flag(self, value) -> int:
        # Record an ORDINARY unbound intent, then force grant_bound to a bypass
        # value WITHOUT populating the gb_* columns. The VALIDATING read must still
        # refuse because the binding cells are absent, regardless of the flag.
        did = self.journal.record_delivery_intent(self.IDX, SUPPORTED_DELIVERY_ITEM_ID)
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET grant_bound = ? WHERE delivery_id = ?", (value, did))
        return did

    def test_float_flag_bypass_cannot_fabricate_a_grant(self) -> None:
        # SQLite's INTEGER affinity coerces an integral 1.0 to the integer 1, so the
        # flag read reports bound -- but the VALIDATING read still refuses because
        # the binding cells are NULL. A forced flag alone never authorizes anything.
        did = self._plant_unbound_then_force_flag(1.0)
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_text_flag_bypass_cannot_fabricate_a_grant(self) -> None:
        # Numeric TEXT "1" likewise coerces to the integer 1 under INTEGER affinity;
        # the validating read still refuses on the absent binding.
        did = self._plant_unbound_then_force_flag("1")
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_flag_set_but_binding_absent_refused(self) -> None:
        # grant_bound forced to the integer 1 but every gb_* cell is NULL: the flag
        # claims a binding that is not there. is_delivery_grant_bound reports True
        # (it is only a flag read), but the VALIDATING read refuses on partiality.
        did = self._plant_unbound_then_force_flag(1)
        self.assertTrue(self.journal.is_delivery_grant_bound(did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_read_bool_delivery_id_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.read_validated_grant_for_publication(True)

    def test_read_float_delivery_id_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.read_validated_grant_for_publication(0.0)

    def test_read_negative_delivery_id_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.read_validated_grant_for_publication(-1)

    def test_is_grant_bound_bool_id_rejected(self) -> None:
        with self.assertRaises(DeliveryError):
            self.journal.is_delivery_grant_bound(True)


# ===========================================================================
# 8. Read refused for non-INTENT / terminal / unknown states.
# ===========================================================================


class ReadStateGuardTests(GrantBindingTestBase):

    def _bind_one(self) -> int:
        return self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())

    def test_read_after_delivered_refused(self) -> None:
        did = self._bind_one()
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_read_after_failed_refused(self) -> None:
        did = self._bind_one()
        self.journal.resolve_delivery(did, DeliveryState.FAILED, "f")
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_read_after_ambiguous_refused(self) -> None:
        did = self._bind_one()
        self.journal.mark_unresolved_deliveries_ambiguous()
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.AMBIGUOUS)
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_read_unknown_delivery_id_refused(self) -> None:
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(999999)

    def test_read_corrupt_state_refused(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET state = ? WHERE delivery_id = ?",
            ("weird-state", did))
        with self.assertRaises(JournalError):
            self.journal.read_validated_grant_for_publication(did)


# ===========================================================================
# 9. One-shot / duplication / blocking interplay with bindings.
# ===========================================================================


class OneShotAndBlockingTests(GrantBindingTestBase):

    def test_same_receipt_different_binding_still_one_shot(self) -> None:
        # Bind receipt 0, resolve it DELIVERED, then a NEW binding (different run
        # token/operator) for the SAME receipt is refused by the per-receipt rule:
        # a changed binding never re-authorizes a second intent for the receipt.
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.journal.resolve_delivery(did, DeliveryState.DELIVERED, "ok")
        other = make_attempt_binding(operator_attestation="DIFFERENT-OP",
                                     runner_token="tok-2")
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=make_grant_binding(attempt_binding=other))
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_open_bound_intent_blocks_other_receipt(self) -> None:
        # An unresolved bound INTENT blocks a new (bound) intent for a DIFFERENT
        # receipt, exactly like the unbound global block.
        self.journal.record_receipt(1, SUPPORTED_DELIVERY_ITEM_ID, LOC, SND, FLAGS)
        self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        with self.assertRaises(DeliveryError):
            self.journal.record_delivery_intent(
                1, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=make_grant_binding(receipt_idx=1))
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)

    def test_bound_intent_then_ambiguous_blocks_and_read_refuses(self) -> None:
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.journal.mark_unresolved_deliveries_ambiguous()
        self.assertTrue(self.journal.has_blocking_ambiguous_delivery())
        # The ambiguous bound row cannot be read as a grant.
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)


# ===========================================================================
# 10. Concurrency: two connections racing the same bound receipt.
# ===========================================================================


class ConcurrencyTests(GrantBindingTestBase):

    def test_two_connections_racing_same_bound_receipt_one_row(self) -> None:
        other = Journal(self.path)
        try:
            did = self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
            self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
            # Second connection sees the extension (same file) and loses the one-shot.
            self.assertTrue(other.grant_binding_enabled)
            with self.assertRaises(DeliveryError):
                other.record_delivery_intent(
                    self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                    grant_binding=make_grant_binding())
            self.assertEqual(len(self._delivery_rows(self.journal)), 1)
            self.assertEqual(len(self._delivery_rows(other)), 1)
        finally:
            other.close()

    def test_parallel_threads_one_winner(self) -> None:
        # Two real threads, each its own connection, racing the same bound receipt.
        barrier = threading.Barrier(2)
        results: list[object] = []
        lock = threading.Lock()

        def worker() -> None:
            conn = Journal(self.path)
            try:
                barrier.wait(timeout=5)
                try:
                    did = conn.record_delivery_intent(
                        self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                        grant_binding=make_grant_binding())
                    with lock:
                        results.append(("ok", did))
                except JournalError as exc:
                    with lock:
                        results.append(("err", type(exc).__name__))
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(len(errs), 1, results)
        self.assertEqual(len(self._delivery_rows(self.journal)), 1)


# ===========================================================================
# 11. grant_binding module-level validators (pure, fail-closed).
# ===========================================================================


class GrantBindingModuleTests(unittest.TestCase):

    def test_build_rejects_non_snapshot(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                object(), make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_non_attemptbinding(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), object(), operator_authorization_ref="r")

    def test_build_rejects_empty_auth_ref(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), make_attempt_binding(), operator_authorization_ref="")

    def test_build_rejects_bool_auth_ref(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), make_attempt_binding(),
                operator_authorization_ref=True)  # type: ignore[arg-type]

    def test_build_rejects_malformed_binding(self) -> None:
        bad = AttemptBinding(
            operator_attestation="", run_token="x", seed="s", team="0", slot="p",
            exe_sha256="e", loader_sha256="l", code_pointer_hex="c")
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), bad, operator_authorization_ref="r")

    def test_descriptor_is_pinned_to_fixed(self) -> None:
        gb = make_grant_binding()
        self.assertEqual(
            gb.descriptor.binding_segment(), GRANT_DESCRIPTOR.binding_segment())

    def test_binding_is_non_authority(self) -> None:
        gb = make_grant_binding()
        self.assertFalse(gb.is_native_authority)
        self.assertFalse(gb.authorizes_native_publication)

    def test_segment_contains_purpose_and_distinct_from_rehearsal(self) -> None:
        gb = make_grant_binding()
        seg = gb.binding_segment()
        self.assertTrue(seg.startswith(GRANT_BINDING_SCHEME))
        self.assertIn(GRANT_BINDING_PURPOSE, seg)
        # The grant-binding purpose is byte-distinct from the rehearsal purposes.
        self.assertNotIn("direct_id_grant_rehearsal", GRANT_BINDING_PURPOSE)
        self.assertNotIn("receipt_bound_rehearsal", GRANT_BINDING_PURPOSE)

    def test_distinct_bindings_distinct_segments(self) -> None:
        a = make_grant_binding(operator_authorization_ref="REF-A")
        b = make_grant_binding(operator_authorization_ref="REF-B")
        self.assertNotEqual(a.binding_segment(), b.binding_segment())

    def test_validate_segment_rejects_non_string(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding_segment(b"bytes")  # type: ignore[arg-type]
        with self.assertRaises(GrantBindingError):
            validate_grant_binding_segment(None)

    def test_validate_segment_rejects_foreign_scheme(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding_segment("not-the-scheme|x")

    def test_operator_assertion_property_matches_binding_field(self) -> None:
        ab = make_attempt_binding(operator_attestation="ASSERT-ME")
        gb = make_grant_binding(attempt_binding=ab)
        self.assertEqual(gb.operator_assertion, "ASSERT-ME")
        self.assertNotEqual(gb.operator_assertion, gb.operator_authorization_ref)


# ===========================================================================
# 12. Direct-constructor bypass: an INVALID dataclass-built binding is
#     re-validated at ingestion and rolls back (nothing committed).
# ===========================================================================


class DirectConstructorIngestionRollbackTests(GrantBindingTestBase):
    """A GrantBinding built via the dataclass constructor (bypassing the validating
    factory) that embeds an invalid field must be REFUSED by record_delivery_intent
    with GrantBindingStateError, leaving the deliveries table byte-for-byte unchanged.

    Before the repair these committed a grant_bound INTENT, permanently spending the
    receipt one-shot and poisoning the global unresolved slot (a later valid intent
    for ANY receipt was then blocked and the poisoned row could not be read or
    cleared). Each case asserts BOTH the refusal type AND that no row was written.
    """

    def _assert_refused_and_empty(self, gb: GrantBinding) -> None:
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_empty_operator_attestation_refused_and_rolls_back(self) -> None:
        # The review's example: a nested AttemptBinding with operator_attestation="".
        rt = build_run_envelope("run/x", "r", "t", "b")
        bad = AttemptBinding(
            operator_attestation="", run_token=rt, seed="SEED-123", team="0",
            slot="P1", exe_sha256="e", loader_sha256="l", code_pointer_hex="c")
        self._assert_refused_and_empty(raw_grant_binding(attempt_binding=bad))

    def test_non_envelope_run_token_refused_and_rolls_back(self) -> None:
        # A run_token that is a bounded string but NOT the canonical envelope. Before
        # the repair this both committed AND read back as a valid ValidatedGrant.
        bad = AttemptBinding(
            operator_attestation="op", run_token="not-an-envelope", seed="SEED-123",
            team="0", slot="P1", exe_sha256="e", loader_sha256="l",
            code_pointer_hex="c")
        self._assert_refused_and_empty(raw_grant_binding(attempt_binding=bad))

    def test_empty_auth_ref_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(
            raw_grant_binding(operator_authorization_ref=""))

    def test_bool_auth_ref_refused_and_rolls_back(self) -> None:
        # A bool auth ref previously raised a bare AttributeError from inside the
        # transaction (not a JournalError); it must now be a clean fail-closed refusal.
        self._assert_refused_and_empty(
            raw_grant_binding(operator_authorization_ref=True))  # type: ignore[arg-type]

    def test_overlong_auth_ref_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(
            raw_grant_binding(operator_authorization_ref="x" * 5000))

    def test_variant_descriptor_refused_and_rolls_back(self) -> None:
        # A descriptor that is not the fixed GRANT_DESCRIPTOR (here: a different AP id).
        from bridge.grant_descriptors import GrantDescriptor
        variant = GrantDescriptor(
            ap_item_id=9900999, inventory_resource_id=2227368435, quantity=100,
            method_name="acquireInventoryItemMain",
            method_param_types=(
                "System.UInt32", "System.Int32",
                "app.InventoryManager.AcquireItemOptions"),
            method_return_type="System.Void", options_proposal="nil",
            options_tested=False)
        self._assert_refused_and_empty(raw_grant_binding(descriptor=variant))

    def test_refusal_leaves_connection_usable_then_valid_binding_succeeds(self) -> None:
        # After the invalid-constructor refusal rolls back, the receipt one-shot is
        # NOT spent and the global slot is NOT poisoned: a subsequent VALID bound
        # intent on the same receipt still succeeds.
        rt = build_run_envelope("run/x", "r", "t", "b")
        bad = AttemptBinding(
            operator_attestation="", run_token=rt, seed="SEED-123", team="0",
            slot="P1", exe_sha256="e", loader_sha256="l", code_pointer_hex="c")
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=raw_grant_binding(attempt_binding=bad))
        self.assertEqual(self._delivery_rows(self.journal), [])
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
        # And it reads back as a (non-authorizing) ValidatedGrant.
        vg = self.journal.read_validated_grant_for_publication(did)
        self.assertIsInstance(vg, ValidatedGrant)
        self.assertFalse(vg.authorizes_native_publication)


# ===========================================================================
# 13. Identity mismatch: the embedded attempt seed/team/slot must EQUAL the
#     snapshot identity (an internally-contradictory binding is refused).
# ===========================================================================


class AttemptSnapshotIdentityMismatchTests(GrantBindingTestBase):
    """The binding carries the run/build identity (AttemptBinding) AND the bound AP
    identity (snapshot). Their overlapping seed/team/slot must agree. A binding that
    stores one value in the attempt and a conflicting value in the snapshot is
    refused at ingestion and writes nothing -- it is never stored with conflicting
    values side by side.
    """

    def _mismatched_binding(self, *, seed=None, team=None, slot=None) -> GrantBinding:
        # Snapshot identity is the journal's default (SEED-123 / 0 / P1); the attempt
        # binding overrides exactly one overlapping field to a conflicting value.
        ab = make_attempt_binding(
            seed=seed if seed is not None else "SEED-123",
            team=team if team is not None else "0",
            slot=slot if slot is not None else "P1")
        return raw_grant_binding(attempt_binding=ab)

    def test_attempt_seed_mismatch_refused_and_rolls_back(self) -> None:
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=self._mismatched_binding(seed="OTHER-SEED"))
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_attempt_team_mismatch_refused_and_rolls_back(self) -> None:
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=self._mismatched_binding(team="9"))
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_attempt_slot_mismatch_refused_and_rolls_back(self) -> None:
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=self._mismatched_binding(slot="P2"))
        self.assertEqual(self._delivery_rows(self.journal), [])

    def test_consistent_identity_still_binds(self) -> None:
        # The matching case still works: attempt team "0" == snapshot team 0 (str vs
        # int compared as text), seed/slot equal -> a valid bind + read-back.
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
            grant_binding=self._mismatched_binding())  # all defaults: consistent
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
        self.assertTrue(self.journal.is_delivery_grant_bound(did))


# ===========================================================================
# 14. Read path: a planted legacy/foreign stored binding (non-envelope token or
#     contradictory attempt identity) fails closed on read.
# ===========================================================================


class ReadPathStoredInvalidBindingTests(GrantBindingTestBase):
    """The write path now refuses these, but a legacy/foreign writer could have
    stored such cells directly. read_validated_grant_for_publication must re-validate
    the reconstructed binding (via the canonical factory) and refuse, never returning
    a ValidatedGrant for a non-envelope run_token or an attempt/snapshot identity
    mismatch.
    """

    def _bind_one(self) -> int:
        return self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())

    def test_stored_non_envelope_run_token_refused_on_read(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_run_token = ? WHERE delivery_id = ?",
            ("not-an-envelope", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_stored_attempt_seed_mismatch_refused_on_read(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_seed = ? WHERE delivery_id = ?",
            ("OTHER-SEED", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)

    def test_stored_attempt_team_mismatch_refused_on_read(self) -> None:
        did = self._bind_one()
        self._raw_update(
            self.journal,
            "UPDATE deliveries SET gb_team = ? WHERE delivery_id = ?", ("9", did))
        with self.assertRaises(GrantBindingStateError):
            self.journal.read_validated_grant_for_publication(did)


# ===========================================================================
# 15. validate_grant_binding (the canonical full-dataclass revalidator).
# ===========================================================================


class ValidateGrantBindingModuleTests(unittest.TestCase):
    """Unit tests for the pure, fail-closed validate_grant_binding gate that both the
    ingestion path and (via build_grant_binding on reconstruction) the read path rely
    on. It re-validates a fully-constructed GrantBinding and returns a canonical one.
    """

    def test_accepts_a_valid_binding_and_returns_canonical(self) -> None:
        gb = make_grant_binding()
        out = validate_grant_binding(gb)
        self.assertIsInstance(out, GrantBinding)
        self.assertEqual(out.binding_segment(), gb.binding_segment())
        self.assertEqual(out.descriptor.binding_segment(),
                         GRANT_DESCRIPTOR.binding_segment())

    def test_rejects_non_grantbinding(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(object())

    def test_rejects_empty_operator_attestation(self) -> None:
        rt = build_run_envelope("run/x", "r", "t", "b")
        bad = AttemptBinding(
            operator_attestation="", run_token=rt, seed="SEED-123", team="0",
            slot="P1", exe_sha256="e", loader_sha256="l", code_pointer_hex="c")
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(attempt_binding=bad))

    def test_rejects_non_envelope_run_token(self) -> None:
        bad = AttemptBinding(
            operator_attestation="op", run_token="not-an-envelope", seed="SEED-123",
            team="0", slot="P1", exe_sha256="e", loader_sha256="l",
            code_pointer_hex="c")
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(attempt_binding=bad))

    def test_rejects_bool_auth_ref(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(
                raw_grant_binding(operator_authorization_ref=True))  # type: ignore[arg-type]

    def test_rejects_empty_auth_ref(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(operator_authorization_ref=""))

    def test_rejects_variant_descriptor(self) -> None:
        from bridge.grant_descriptors import GrantDescriptor
        variant = GrantDescriptor(
            ap_item_id=9900999, inventory_resource_id=2227368435, quantity=100,
            method_name="acquireInventoryItemMain",
            method_param_types=(
                "System.UInt32", "System.Int32",
                "app.InventoryManager.AcquireItemOptions"),
            method_return_type="System.Void", options_proposal="nil",
            options_tested=False)
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(descriptor=variant))

    def test_rejects_attempt_identity_mismatch(self) -> None:
        ab = make_attempt_binding(seed="OTHER-SEED")  # snapshot default is SEED-123
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(attempt_binding=ab))

    def test_build_grant_binding_rejects_non_envelope_run_token(self) -> None:
        # The canonical factory itself now enforces the envelope (the read path
        # reconstructs through it, so the enforcement covers stored rows too).
        bad = AttemptBinding(
            operator_attestation="op", run_token="not-an-envelope", seed="SEED-123",
            team="0", slot="P1", exe_sha256="e", loader_sha256="l",
            code_pointer_hex="c")
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), bad, operator_authorization_ref="r")

    def test_build_grant_binding_rejects_identity_mismatch(self) -> None:
        ab = make_attempt_binding(seed="OTHER-SEED")
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                make_snapshot(), ab, operator_authorization_ref="r")


# ===========================================================================
# 16. Poisoned-snapshot / malformed-descriptor direct-constructor bindings are
#     re-validated at INGESTION and roll back (nothing committed, conn usable).
# ===========================================================================


class PoisonedSnapshotIngestionRollbackTests(GrantBindingTestBase):
    """The ReceiptSnapshot dataclass has NO __post_init__, so a direct-constructor
    GrantBinding can embed a snapshot whose fields are a bool / integral-float /
    out-of-domain value (``receipt_idx=False`` or ``0.0``, ``flags=False``,
    ``schema_version=True``, a variant item/game), or no snapshot at all
    (``snapshot=None``), or a non-descriptor object. A bool/integral-float compares
    ``==`` to an int, so before the repair such a value could slip past the journal's
    tuple-equality drift checks, be framed, persisted, and read back as a valid
    ValidatedGrant. record_delivery_intent must now re-validate through the canonical
    factory and REFUSE with GrantBindingStateError (a DeliveryError) -- NEVER a bare
    AttributeError leaking out of the transaction -- leaving the deliveries table
    byte-for-byte unchanged and the connection usable.
    """

    def _assert_refused_and_empty(self, gb) -> None:
        # The refusal is a GrantBindingStateError (NOT a bare AttributeError/TypeError)
        # and the deliveries table stays empty.
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=gb)
        self.assertEqual(self._delivery_rows(self.journal), [])

    def _poison_snapshot(self, **replacements):
        # A valid default snapshot (receipt_idx 0, supported item, journal identity)
        # with exactly ONE field replaced to a poisoned value via dataclasses.replace.
        return raw_grant_binding(
            snapshot=dataclasses.replace(make_snapshot(), **replacements))

    def test_snapshot_receipt_idx_false_refused_and_rolls_back(self) -> None:
        # bool False == 0; must NOT read as receipt index 0.
        self._assert_refused_and_empty(self._poison_snapshot(receipt_idx=False))

    def test_snapshot_receipt_idx_float_refused_and_rolls_back(self) -> None:
        # integral float 0.0 == 0; must NOT be coerced to receipt index 0.
        self._assert_refused_and_empty(self._poison_snapshot(receipt_idx=0.0))

    def test_snapshot_flags_false_refused_and_rolls_back(self) -> None:
        # bool False == 0; a flags field must be a genuine int.
        self._assert_refused_and_empty(self._poison_snapshot(flags=False))

    def test_snapshot_flags_float_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(flags=0.0))

    def test_snapshot_schema_version_true_refused_and_rolls_back(self) -> None:
        # bool True == 1 == SCHEMA_VERSION; must NOT read as the schema version.
        self._assert_refused_and_empty(self._poison_snapshot(schema_version=True))

    def test_snapshot_item_id_bool_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(item_id=True))

    def test_snapshot_team_float_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(team=0.0))

    def test_snapshot_sender_player_bool_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(sender_player=True))

    def test_snapshot_variant_game_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(game="Some Other Game"))

    def test_snapshot_empty_seed_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(self._poison_snapshot(seed=""))

    def test_snapshot_none_refused_and_rolls_back(self) -> None:
        # A missing snapshot must be a clean refusal, never a bare AttributeError from
        # grant_binding.snapshot.receipt_idx inside the ingestion path.
        self._assert_refused_and_empty(raw_grant_binding(snapshot=None))

    def test_snapshot_object_refused_and_rolls_back(self) -> None:
        # An arbitrary object in the snapshot slot (duck-typed or not) is refused.
        self._assert_refused_and_empty(raw_grant_binding(snapshot=object()))

    def test_descriptor_none_refused_and_rolls_back(self) -> None:
        # descriptor=None must be a clean refusal, never a bare AttributeError from
        # descriptor.binding_segment() inside the transaction.
        self._assert_refused_and_empty(raw_grant_binding(descriptor=None))

    def test_descriptor_object_refused_and_rolls_back(self) -> None:
        self._assert_refused_and_empty(raw_grant_binding(descriptor=object()))

    def test_descriptor_invalid_numeric_refused_and_rolls_back(self) -> None:
        # A GrantDescriptor-shaped record with a numeric field poisoned to a
        # bool/float is a variant and is refused (never the fixed descriptor).
        from bridge.grant_descriptors import GrantDescriptor
        bad = GrantDescriptor(
            ap_item_id=True, inventory_resource_id=2227368435, quantity=100,
            method_name="acquireInventoryItemMain",
            method_param_types=(
                "System.UInt32", "System.Int32",
                "app.InventoryManager.AcquireItemOptions"),
            method_return_type="System.Void", options_proposal="nil",
            options_tested=False)
        self._assert_refused_and_empty(raw_grant_binding(descriptor=bad))

    def test_connection_usable_after_poisoned_snapshot_refusal(self) -> None:
        # After a poisoned-snapshot refusal rolls back, the receipt one-shot is NOT
        # spent and the global slot is NOT poisoned: a subsequent VALID bound intent
        # on the same receipt still succeeds and reads back (non-authorizing).
        with self.assertRaises(GrantBindingStateError):
            self.journal.record_delivery_intent(
                self.IDX, SUPPORTED_DELIVERY_ITEM_ID,
                grant_binding=self._poison_snapshot(receipt_idx=False))
        self.assertEqual(self._delivery_rows(self.journal), [])
        did = self.journal.record_delivery_intent(
            self.IDX, SUPPORTED_DELIVERY_ITEM_ID, grant_binding=make_grant_binding())
        self.assertEqual(self.journal.delivery_state(did), DeliveryState.INTENT)
        vg = self.journal.read_validated_grant_for_publication(did)
        self.assertIsInstance(vg, ValidatedGrant)
        self.assertFalse(vg.authorizes_native_publication)


# ===========================================================================
# 17. The pure canonical validators refuse poisoned snapshots / descriptors too
#     (the single gate the ingestion AND read paths both route through).
# ===========================================================================


class PoisonedSnapshotModuleValidatorTests(unittest.TestCase):
    """build_grant_binding and validate_grant_binding are the canonical gate. Each
    must refuse a bool/integral-float/out-of-domain snapshot field, a None/foreign
    snapshot, and a None/foreign/variant descriptor with a GrantBindingError (never a
    bare AttributeError), so the fix holds at the factory itself -- which the durable
    read path reconstructs through.
    """

    def _poisoned(self, **replacements) -> GrantBinding:
        return raw_grant_binding(
            snapshot=dataclasses.replace(make_snapshot(), **replacements))

    def test_build_rejects_receipt_idx_false(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), receipt_idx=False),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_receipt_idx_float(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), receipt_idx=0.0),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_flags_false(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), flags=False),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_schema_version_true(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), schema_version=True),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_variant_item(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), item_id=9900003),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_variant_game(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                dataclasses.replace(make_snapshot(), game="Other Game"),
                make_attempt_binding(), operator_authorization_ref="r")

    def test_build_rejects_none_snapshot(self) -> None:
        with self.assertRaises(GrantBindingError):
            build_grant_binding(
                None, make_attempt_binding(), operator_authorization_ref="r")

    def test_validate_rejects_receipt_idx_false(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(self._poisoned(receipt_idx=False))

    def test_validate_rejects_receipt_idx_float(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(self._poisoned(receipt_idx=0.0))

    def test_validate_rejects_flags_false(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(self._poisoned(flags=False))

    def test_validate_rejects_schema_version_true(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(self._poisoned(schema_version=True))

    def test_validate_rejects_none_snapshot(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(snapshot=None))

    def test_validate_rejects_object_snapshot(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(snapshot=object()))

    def test_validate_rejects_none_descriptor(self) -> None:
        # Must refuse on the descriptor type BEFORE calling binding_segment() on None.
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(descriptor=None))

    def test_validate_rejects_object_descriptor(self) -> None:
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(descriptor=object()))

    def test_validate_rejects_invalid_numeric_descriptor(self) -> None:
        from bridge.grant_descriptors import GrantDescriptor
        bad = GrantDescriptor(
            ap_item_id=True, inventory_resource_id=2227368435, quantity=100,
            method_name="acquireInventoryItemMain",
            method_param_types=(
                "System.UInt32", "System.Int32",
                "app.InventoryManager.AcquireItemOptions"),
            method_return_type="System.Void", options_proposal="nil",
            options_tested=False)
        with self.assertRaises(GrantBindingError):
            validate_grant_binding(raw_grant_binding(descriptor=bad))


if __name__ == "__main__":
    unittest.main()
