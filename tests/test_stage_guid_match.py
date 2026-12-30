"""Tests for :mod:`bridge.stage_guid_match` (pure stage-GUID acquisition match).

Exercises :func:`match_transitions` and :class:`StageItemKey` on synthetic snapshots fed through the real IPC parser
(``bridge.ipc.validate_observer_blob``); candidate keys are always passed in explicitly.

Run:  python -I -m unittest tests.test_stage_guid_match -v
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.ipc import validate_observer_blob  # noqa: E402
from bridge.stage_guid_match import (  # noqa: E402
    StageItemKey,
    UINT32_MAX,
    ZERO_GUID,
    match_transitions,
)

# Canonical lowercase 8-4-4-4-12 GUIDs used by the synthetic fixtures.
GUID_A = "11111111-2222-3333-4444-555555555555"
GUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
GUID_C = "01234567-89ab-cdef-0123-456789abcdef"


def _snapshot(
    collectibles_items,
    *,
    sequence=1,
    boot_id="boot-1",
    collectibles_known=True,
    collectibles_truncated=False,
    collectibles_incomplete=None,
):
    """Build a validated ObserverSnapshot from a SYNTHETIC blob via the real parser.

    ``collectibles_items`` is a list of dicts in the Lua observer's shape
    ``{"guid","stage_id","item_id","got"}``. ``collectibles_incomplete`` adds the
    raw ``incomplete`` flag the typed snapshot does not surface (the function
    reads it from ``raw``); None omits the key entirely.
    """
    collectibles = {
        "known": collectibles_known,
        "truncated": collectibles_truncated,
        "items": collectibles_items,
    }
    if collectibles_incomplete is not None:
        collectibles["incomplete"] = collectibles_incomplete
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
        "collectibles": collectibles,
        "errors": [],
    }
    return validate_observer_blob(blob)


def _coll(guid, stage_id, item_id, got):
    return {"guid": guid, "stage_id": stage_id, "item_id": item_id, "got": got}


class TestStageItemKey(unittest.TestCase):
    def test_valid_key(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        self.assertEqual(key.guid, GUID_A)
        self.assertEqual((key.stage_id, key.item_id), (3, 9))

    def test_uint32_bounds(self) -> None:
        StageItemKey(GUID_A, 0, 0)
        StageItemKey(GUID_A, UINT32_MAX, UINT32_MAX)

    def test_zero_guid_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageItemKey(ZERO_GUID, 1, 1)

    def test_malformed_guid_rejected(self) -> None:
        for bad in (
            "not-a-guid",
            "11111111222233334444555555555555",      # no dashes
            "1111111-2222-3333-4444-555555555555",   # short first group
            "11111111-2222-3333-4444-55555555555G",  # non-hex
            GUID_B.upper(),                          # uppercase (not canonical)
            "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",   # uppercase literal
            "",
            123,
        ):
            with self.assertRaises(ValueError):
                StageItemKey(bad, 1, 1)

    def test_bool_ids_rejected(self) -> None:
        # bool is an int subclass; a True/False id is a type confusion.
        with self.assertRaises(ValueError):
            StageItemKey(GUID_A, True, 1)
        with self.assertRaises(ValueError):
            StageItemKey(GUID_A, 1, False)

    def test_out_of_range_ids_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageItemKey(GUID_A, -1, 1)
        with self.assertRaises(ValueError):
            StageItemKey(GUID_A, 1, UINT32_MAX + 1)

    def test_non_int_ids_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StageItemKey(GUID_A, "3", 9)

    def test_hashable_and_equal(self) -> None:
        self.assertEqual(StageItemKey(GUID_A, 1, 2), StageItemKey(GUID_A, 1, 2))
        self.assertEqual(len({StageItemKey(GUID_A, 1, 2),
                              StageItemKey(GUID_A, 1, 2)}), 1)


class TestPositiveMatching(unittest.TestCase):
    def test_single_false_to_true(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), (key,))

    def test_multiple_matches_sorted_unique(self) -> None:
        ka = StageItemKey(GUID_A, 3, 9)
        kb = StageItemKey(GUID_B, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False), _coll(GUID_B, 3, 9, False)])
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_B, 3, 9, True)],
                        sequence=2)
        result = match_transitions(prev, cur, [kb, ka])  # supplied out of order
        # Deterministic, sorted by (guid, stage_id, item_id); GUID_A < GUID_B.
        self.assertEqual(result, (ka, kb))

    def test_only_candidate_matched(self) -> None:
        # Two rows flip; only the candidate key is reported.
        ka = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False), _coll(GUID_B, 3, 9, False)])
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_B, 3, 9, True)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [ka]), (ka,))

    def test_same_guid_wrong_stage_not_matched(self) -> None:
        # Candidate is GUID_A/stage 3/item 9; the flip is on the SAME guid but a
        # different stage -> the composite key differs -> no match.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 99, 9, False)])
        cur = _snapshot([_coll(GUID_A, 99, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_same_guid_wrong_item_not_matched(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 999, False)])
        cur = _snapshot([_coll(GUID_A, 3, 999, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())


class TestNonAcquisitions(unittest.TestCase):
    def test_initial_true_not_matched(self) -> None:
        # Key absent on the previous side (initial / newly appearing True).
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_unknown_to_true_not_matched(self) -> None:
        # got None -> True: the None row does not contribute a baseline value.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, None)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_true_to_true_not_matched(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_true_to_false_not_matched(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_row_missing_current_not_matched(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_current_unknown_got_not_matched(self) -> None:
        # false -> None (unknown) is not an acquisition.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, None)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())


class TestObservationTrust(unittest.TestCase):
    def test_missing_previous_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1)
        self.assertEqual(match_transitions(None, cur, [key]), ())

    def test_cross_boot_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=9, boot_id="boot-1")
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=1, boot_id="boot-2")
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_sequence_gap_yields_empty(self) -> None:
        # Not adjacent (+1): a jump means a possibly-missed snapshot; untrusted.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=3)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_sequence_regression_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=5)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=4)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_same_sequence_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=2)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_collectibles_unknown_either_side_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1,
                         collectibles_known=False)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())
        prev2 = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur2 = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2,
                         collectibles_known=False)
        self.assertEqual(match_transitions(prev2, cur2, [key]), ())

    def test_collectibles_truncated_either_side_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1,
                         collectibles_truncated=True)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_collectibles_incomplete_raw_flag_yields_empty(self) -> None:
        # The typed snapshot has no 'incomplete' field; the function reads the
        # raw blob. A raw incomplete==True on either side must block the match.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1,
                         collectibles_incomplete=True)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())
        prev2 = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur2 = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2,
                         collectibles_incomplete=True)
        self.assertEqual(match_transitions(prev2, cur2, [key]), ())

    def test_incomplete_false_still_matches(self) -> None:
        # incomplete explicitly False (not flagged) must NOT block a real match.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1,
                         collectibles_incomplete=False)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2,
                        collectibles_incomplete=False)
        self.assertEqual(match_transitions(prev, cur, [key]), (key,))


class TestDuplicatesAndMalformed(unittest.TestCase):
    def test_duplicate_candidate_keys_raise(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            match_transitions(prev, cur, [key, StageItemKey(GUID_A, 3, 9)])

    def test_non_stageitemkey_candidate_raises(self) -> None:
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        with self.assertRaises(ValueError):
            match_transitions(prev, cur, [("not", "a", "key")])

    def test_duplicate_observed_composite_key_yields_empty(self) -> None:
        # Two observed rows with the SAME composite key on the current side:
        # ambiguous observation -> fail closed with empty (not raise).
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_A, 3, 9, True)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_duplicate_observed_key_conflicting_got_yields_empty(self) -> None:
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_A, 3, 9, False)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_duplicate_observed_key_known_plus_unknown_previous_yields_empty(self) -> None:
        # Previous side observes the SAME valid composite identity twice: one row
        # with a known got (False) and one with an unknown got (None). The unknown
        # row must not be silently dropped ahead of duplicate detection: the
        # duplicate identity is ambiguous, so fail closed with empty even though the
        # current side cleanly shows True.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False), _coll(GUID_A, 3, 9, None)],
                         sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_duplicate_observed_key_unknown_then_known_previous_yields_empty(self) -> None:
        # Same as above but with the rows in the OPPOSITE order (unknown first,
        # then known): duplicate detection must not depend on which row comes first.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, None), _coll(GUID_A, 3, 9, False)],
                         sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_duplicate_observed_key_known_plus_unknown_current_yields_empty(self) -> None:
        # Current side observes the SAME valid composite identity twice (known True
        # plus unknown None). Ambiguous observation -> fail closed with empty.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True), _coll(GUID_A, 3, 9, None)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_duplicate_observed_key_unknown_then_known_current_yields_empty(self) -> None:
        # Opposite row order on the current side (unknown first, then known True).
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, None), _coll(GUID_A, 3, 9, True)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())

    def test_empty_candidates_yields_empty(self) -> None:
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, []), ())

    def test_zero_guid_observed_row_skipped(self) -> None:
        # A quarantine (all-zero) GUID row in the observation contributes nothing
        # and cannot match any (nonzero) candidate.
        key = StageItemKey(GUID_A, 3, 9)
        prev = _snapshot([_coll(ZERO_GUID, 3, 9, False), _coll(GUID_A, 3, 9, False)],
                         sequence=1)
        cur = _snapshot([_coll(ZERO_GUID, 3, 9, True), _coll(GUID_A, 3, 9, True)],
                        sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), (key,))

    def test_candidate_absent_from_observation_yields_empty(self) -> None:
        # A valid candidate that is simply never observed does not match.
        key = StageItemKey(GUID_C, 7, 7)
        prev = _snapshot([_coll(GUID_A, 3, 9, False)], sequence=1)
        cur = _snapshot([_coll(GUID_A, 3, 9, True)], sequence=2)
        self.assertEqual(match_transitions(prev, cur, [key]), ())


if __name__ == "__main__":
    unittest.main()
