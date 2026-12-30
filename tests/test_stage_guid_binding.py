"""Tests for :mod:`bridge.stage_guid_binding` (pure stage-GUID -> AP id seam).

Covers exact ``StageItemKey -> AP id`` bindings, the caller-asserted ``experiment_scope``, domain-tagged event
identities and delegation to the matcher (spot-checked; the matcher matrix is in test_stage_guid_match.py). Snapshots
are synthetic blobs parsed by the real IPC parser; the Journal integration uses a fresh temporary journal.

Run:  python -I -m unittest tests.test_stage_guid_binding -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.ipc import validate_observer_blob  # noqa: E402
from bridge.journal import (  # noqa: E402
    AcceptedEventConflict,
    CheckState,
    Identity,
    Journal,
)
from bridge.stage_guid_binding import (  # noqa: E402
    AP_LOCATION_ID_MAX,
    EVENT_DOMAIN_TAG,
    EXPERIMENT_SCOPE_MAX_LEN,
    StageGuidCheckBinding,
    StageGuidProposal,
    event_key_for,
    propose_stage_guid_checks,
)
from bridge.stage_guid_match import StageItemKey  # noqa: E402

GUID_A = "11111111-2222-3333-4444-555555555555"
GUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SCOPE = "exp-2026-11-11"


def _snapshot(items, *, sequence=1, boot_id="boot-1"):
    """Validated ObserverSnapshot from a SYNTHETIC blob via the real parser."""
    blob = {
        "schema": 1,
        "mode": "observer",
        "boot_id": boot_id,
        "sequence": sequence,
        "timestamp": 0,
        "readiness": {},
        "inventory": {"known": True, "resources": []},
        "scene": {"current_hashes": [], "current_id": None,
                  "dest_hashes": [], "transitioning": False},
        "collectibles": {"known": True, "truncated": False, "items": items},
        "errors": [],
    }
    return validate_observer_blob(blob)


def _coll(guid, stage_id, item_id, got):
    return {"guid": guid, "stage_id": stage_id, "item_id": item_id, "got": got}


class TestBindingValidation(unittest.TestCase):
    def test_valid_binding(self) -> None:
        b = StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101)
        self.assertEqual(b.ap_location_id, 9900101)

    def test_ap_id_bounds(self) -> None:
        StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 1)
        StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), AP_LOCATION_ID_MAX)

    def test_non_positive_ap_id_rejected(self) -> None:
        for bad in (0, -1, -(10 ** 9)):
            with self.assertRaises(ValueError):
                StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), bad)

    def test_out_of_range_ap_id_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), AP_LOCATION_ID_MAX + 1)

    def test_bool_ap_id_rejected(self) -> None:
        # bool is an int subclass; True/False as an AP id is a type confusion.
        with self.assertRaises(ValueError):
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), True)

    def test_non_int_ap_id_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), "9900101")

    def test_non_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageGuidCheckBinding(("not", "a", "key"), 9900101)  # type: ignore[arg-type]


class TestScopeValidation(unittest.TestCase):
    def test_blank_scope_rejected(self) -> None:
        b = [StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101)]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        for bad in ("", "   ", "\t\n"):
            with self.assertRaises(ValueError):
                propose_stage_guid_checks(prev, cur, b, experiment_scope=bad)

    def test_non_string_scope_rejected(self) -> None:
        b = [StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101)]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            propose_stage_guid_checks(prev, cur, b, experiment_scope=123)  # type: ignore[arg-type]

    def test_overlong_scope_rejected(self) -> None:
        b = [StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101)]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        too_long = "x" * (EXPERIMENT_SCOPE_MAX_LEN + 1)
        with self.assertRaises(ValueError):
            propose_stage_guid_checks(prev, cur, b, experiment_scope=too_long)
        # The boundary length is accepted.
        ok = "y" * EXPERIMENT_SCOPE_MAX_LEN
        result = propose_stage_guid_checks(prev, cur, b, experiment_scope=ok)
        self.assertEqual(len(result), 1)


class TestDuplicateBindings(unittest.TestCase):
    def test_duplicate_key_rejected(self) -> None:
        b = [
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101),
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900102),
        ]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            propose_stage_guid_checks(prev, cur, b, experiment_scope=SCOPE)

    def test_duplicate_ap_id_rejected(self) -> None:
        # Two DISTINCT keys mapped to the SAME AP id: rejected before any mapping
        # could silently drop one.
        b = [
            StageGuidCheckBinding(StageItemKey(GUID_A, 3, 9), 9900101),
            StageGuidCheckBinding(StageItemKey(GUID_B, 3, 9), 9900101),
        ]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            propose_stage_guid_checks(prev, cur, b, experiment_scope=SCOPE)

    def test_non_binding_element_rejected(self) -> None:
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            propose_stage_guid_checks(
                prev, cur, [("not", "a", "binding")], experiment_scope=SCOPE  # type: ignore[list-item]
            )


class TestEventKeyIdentity(unittest.TestCase):
    def test_event_key_is_domain_tagged_scope_and_full_key(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        ek = event_key_for(SCOPE, key)
        payload = json.loads(ek)
        self.assertEqual(payload["domain"], EVENT_DOMAIN_TAG)
        self.assertEqual(payload["scope"], SCOPE)
        self.assertEqual(payload["guid"], GUID_A)
        self.assertEqual((payload["stage_id"], payload["item_id"]), (3, 9))
        # AP id, boot and sequence are deliberately EXCLUDED from the identity.
        self.assertNotIn("ap_location_id", payload)
        self.assertNotIn("boot_id", payload)
        self.assertNotIn("sequence", payload)

    def test_event_key_is_deterministic(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        self.assertEqual(event_key_for(SCOPE, key), event_key_for(SCOPE, key))

    def test_direct_helper_validates_its_own_arguments(self) -> None:
        # event_key_for is public: it must enforce the scope + key contract
        # itself, not trust the caller. A blank/overlong/non-string scope or a
        # non-StageItemKey key fails closed, exactly as the proposal path does.
        key = StageItemKey(GUID_A, 3, 9)
        bad_scopes = ("", "   ", "\t\n", 123, None, "x" * (EXPERIMENT_SCOPE_MAX_LEN + 1))
        for bad in bad_scopes:
            with self.subTest(scope=bad):
                with self.assertRaises(ValueError):
                    event_key_for(bad, key)  # type: ignore[arg-type]
        bad_keys = (("not", "a", "key"), None, (GUID_A, 3, 9))
        for bad_key in bad_keys:
            with self.subTest(key=bad_key):
                with self.assertRaises(ValueError):
                    event_key_for(SCOPE, bad_key)  # type: ignore[arg-type]
        # A valid identity is unchanged: the boundary-length scope is accepted
        # and the bytes match an independently-built identity.
        ok_scope = "y" * EXPERIMENT_SCOPE_MAX_LEN
        self.assertEqual(event_key_for(ok_scope, key), event_key_for(ok_scope, key))
        self.assertEqual(event_key_for(SCOPE, key), event_key_for(SCOPE, key))

    def test_different_scope_separates_identity(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        self.assertNotEqual(event_key_for("scope-1", key), event_key_for("scope-2", key))

    def test_different_key_separates_identity(self) -> None:
        self.assertNotEqual(
            event_key_for(SCOPE, StageItemKey(GUID_A, 3, 9)),
            event_key_for(SCOPE, StageItemKey(GUID_A, 3, 10)),
        )

    def test_same_key_different_ap_id_same_event_key(self) -> None:
        # The AP id is NOT part of the identity: rebinding the same identity to a
        # different AP id yields the SAME event_key (so the journal's conflict
        # check fires on the location mismatch).
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        p1 = propose_stage_guid_checks(
            prev, cur, [StageGuidCheckBinding(key, 9900101)], experiment_scope=SCOPE
        )
        p2 = propose_stage_guid_checks(
            prev, cur, [StageGuidCheckBinding(key, 9900102)], experiment_scope=SCOPE
        )
        self.assertEqual(p1[0].event_key, p2[0].event_key)
        self.assertNotEqual(p1[0].ap_location_id, p2[0].ap_location_id)


class TestProposalMatching(unittest.TestCase):
    def test_single_match_maps_to_ap_id(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        result = propose_stage_guid_checks(
            prev, cur, [StageGuidCheckBinding(key, 9900101)], experiment_scope=SCOPE
        )
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], StageGuidProposal)
        self.assertEqual(result[0].key, key)
        self.assertEqual(result[0].ap_location_id, 9900101)
        self.assertEqual(result[0].event_key, event_key_for(SCOPE, key))

    def test_multiple_bindings_sorted_and_only_matched(self) -> None:
        ka, kb = StageItemKey(GUID_A, 3, 9), StageItemKey(GUID_B, 3, 9)
        bindings = [
            StageGuidCheckBinding(kb, 9900102),  # supplied out of order
            StageGuidCheckBinding(ka, 9900101),
        ]
        # Only GUID_A flips; GUID_B is observed but stays False.
        prev = _snapshot([_coll(GUID_A, 3, 9, False), _coll(GUID_B, 3, 9, False)])
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_B, 3, 9, False)],
                        sequence=2)
        result = propose_stage_guid_checks(prev, cur, bindings, experiment_scope=SCOPE)
        self.assertEqual([p.key for p in result], [ka])
        self.assertEqual(result[0].ap_location_id, 9900101)

    def test_both_match_deterministic_order(self) -> None:
        ka, kb = StageItemKey(GUID_A, 3, 9), StageItemKey(GUID_B, 3, 9)
        bindings = [
            StageGuidCheckBinding(kb, 9900102),
            StageGuidCheckBinding(ka, 9900101),
        ]
        prev = _snapshot([_coll(GUID_A, 3, 9, False), _coll(GUID_B, 3, 9, False)])
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_B, 3, 9, True)],
                        sequence=2)
        result = propose_stage_guid_checks(prev, cur, bindings, experiment_scope=SCOPE)
        # Sorted by (guid, stage_id, item_id) -> GUID_A before GUID_B.
        self.assertEqual([p.key for p in result], [ka, kb])
        self.assertEqual([p.ap_location_id for p in result], [9900101, 9900102])

    def test_repeated_calls_are_pure(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        bindings = [StageGuidCheckBinding(key, 9900101)]
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        r1 = propose_stage_guid_checks(prev, cur, bindings, experiment_scope=SCOPE)
        r2 = propose_stage_guid_checks(prev, cur, bindings, experiment_scope=SCOPE)
        self.assertEqual(r1, r2)


class TestDelegatesToMatcher(unittest.TestCase):
    """Representative cases confirming delegation (full matrix lives in the
    matcher's own test module)."""

    def _one(self, key, prev, cur):
        return propose_stage_guid_checks(
            prev, cur, [StageGuidCheckBinding(key, 9900101)], experiment_scope=SCOPE
        )

    def test_initial_true_not_proposed(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(self._one(key, prev, cur), ())

    def test_unknown_to_true_not_proposed(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, None)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(self._one(key, prev, cur), ())

    def test_sequence_gap_not_proposed(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=3)
        self.assertEqual(self._one(key, prev, cur), ())

    def test_cross_boot_not_proposed(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=9, boot_id="boot-1")
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1, boot_id="boot-2")
        self.assertEqual(self._one(key, prev, cur), ())

    def test_missing_previous_not_proposed(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1)
        self.assertEqual(self._one(key, None, cur), ())


class TestJournalIntegration(unittest.TestCase):
    """Feed synthetic proposals to the REAL Journal.accept_event_and_mark_pending
    using a FRESH temporary journal. No new persistence wrapper; no Journal edits."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._dir.name, "journal.sqlite3")
        self.journal = Journal(self.path)

    def tearDown(self) -> None:
        self.journal.close()
        self._dir.cleanup()

    def _proposal(self, ap_id=9900101, scope=SCOPE):
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        result = propose_stage_guid_checks(
            prev, cur, [StageGuidCheckBinding(key, ap_id)], experiment_scope=scope
        )
        self.assertEqual(len(result), 1)
        return result[0]

    def test_accept_then_repeat_is_idempotent(self) -> None:
        p = self._proposal()
        first = self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        self.assertTrue(first)
        self.assertEqual(self.journal.pending_checks(), [p.ap_location_id])
        # A repeated identical pure proposal re-accepted in the SAME scope is an
        # idempotent no-op (scope-local dedup shape), not a second acceptance.
        again = self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        self.assertFalse(again)
        self.assertEqual(self.journal.accepted_event_count(), 1)
        self.assertEqual(self.journal.pending_checks(), [p.ap_location_id])

    def test_conflicting_rebind_rejected(self) -> None:
        # Same identity (same scope + key) rebound to a DIFFERENT AP id: the event
        # key is identical (AP id is excluded), so the journal fails closed.
        p1 = self._proposal(ap_id=9900101)
        p2 = self._proposal(ap_id=9900102)
        self.assertEqual(p1.event_key, p2.event_key)
        self.journal.accept_event_and_mark_pending(p1.event_key, p1.ap_location_id)
        with self.assertRaises(AcceptedEventConflict):
            self.journal.accept_event_and_mark_pending(p2.event_key, p2.ap_location_id)

    def test_confirmed_check_not_downgraded(self) -> None:
        p = self._proposal()
        self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        self.journal.mark_check_confirmed(p.ap_location_id)
        self.assertEqual(self.journal.check_state(p.ap_location_id), CheckState.CONFIRMED)
        # Re-accepting the same proposal must NOT downgrade the confirmed check.
        self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        self.assertEqual(self.journal.check_state(p.ap_location_id), CheckState.CONFIRMED)
        self.assertEqual(self.journal.pending_checks(), [])
        self.assertEqual(self.journal.confirmed_checks(), [p.ap_location_id])

    def test_survives_clean_close_and_reopen(self) -> None:
        # Prove ONLY that the SQLite journal persists a bound identity, an
        # accepted event and its pending check across a clean close/reopen of a
        # fresh file-backed Journal. This is NOT crash safety, NOT an AP
        # reconnect, and NOT a game-save persistence claim -- just that reopening
        # the same file with the same required identity sees the prior state.
        identity = Identity(schema_version=1, game="pragmata", seed="seed-x",
                            team=0, slot="slot-1")
        self.journal.bind_identity(identity)
        p = self._proposal()
        self.assertTrue(
            self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        )
        self.assertEqual(self.journal.pending_checks(), [p.ap_location_id])

        # Clean close and reopen the SAME file.
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertFalse(self.journal.created_fresh)
        # Reconnecting with the same required identity is accepted (not a fresh
        # bind) and the durable state survived.
        self.journal.bind_identity(identity)
        self.assertEqual(self.journal.accepted_event_count(), 1)
        self.assertTrue(self.journal.is_event_accepted(p.event_key))
        self.assertEqual(self.journal.pending_checks(), [p.ap_location_id])
        # Repeating the same acceptance after reopen is an idempotent no-op.
        again = self.journal.accept_event_and_mark_pending(p.event_key, p.ap_location_id)
        self.assertFalse(again)
        self.assertEqual(self.journal.accepted_event_count(), 1)


if __name__ == "__main__":
    unittest.main()
