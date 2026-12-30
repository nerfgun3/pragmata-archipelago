"""Tests for :mod:`bridge.snapshot_checks` (pure mode-qualified pair predicate).

Exercises :func:`is_mode_qualified_pair` on synthetic snapshots fed through the real IPC parser
(``bridge.ipc.validate_observer_blob``), including the optional ``game_mode`` object. The predicate is a
mode-qualification label, not pickup attribution or a pause detector.

Run:  python -I tests/test_snapshot_checks.py -v
"""

from __future__ import annotations

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.ipc import validate_observer_blob  # noqa: E402
from bridge.snapshot_checks import (  # noqa: E402
    REQUIRED_PHASE,
    is_mode_qualified,
    is_mode_qualified_pair,
    is_same_boot_step,
    is_strict_int,
    reject_duplicate_keys,
)

# The exact in-gameplay game_mode tuple observed at seq 105+ in the one capture.
IN_GAMEPLAY_MODE = {
    "status": "ok",
    "reason": None,
    "manager_present": True,
    "manager_type": "app.MainModeManager",
    "is_in_gameplay": True,
    "is_mode_transition_requested": False,
    "in_game_mode_present": True,
    "in_game_mode_type": "app.InGameMode",
    "current_phase": 20,
    "phase_type": "app.InGameMode.InGameModePhase",
    "is_playable": True,
}

# The loading-region tuple observed at seq 99 / 100 (phase ramp, not in gameplay).
LOADING_MODE = {
    "status": "ok",
    "reason": None,
    "manager_present": True,
    "manager_type": "app.MainModeManager",
    "is_in_gameplay": False,
    "is_mode_transition_requested": False,
    "in_game_mode_present": True,
    "in_game_mode_type": "app.InGameMode",
    "current_phase": 7,
    "phase_type": "app.InGameMode.InGameModePhase",
    "is_playable": False,
}


def _snapshot(game_mode, *, sequence=1, boot_id="boot-1"):
    """Build a validated ObserverSnapshot from a SYNTHETIC blob via the real parser.

    ``game_mode`` is placed verbatim into the blob so it lands in
    ``ObserverSnapshot.raw`` (the typed snapshot does not surface it). Pass the
    sentinel ``_OMIT`` to omit the key entirely; pass ``None`` for explicit null.
    """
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
        "collectibles": {"known": True, "truncated": False, "items": []},
        "errors": [],
    }
    if game_mode is not _OMIT:
        blob["game_mode"] = game_mode
    return validate_observer_blob(blob)


_OMIT = object()


def _gm(**overrides):
    """A copy of the in-gameplay tuple with field overrides (or deletions)."""
    gm = copy.deepcopy(IN_GAMEPLAY_MODE)
    for key, value in overrides.items():
        if value is _OMIT:
            gm.pop(key, None)
        else:
            gm[key] = value
    return gm


def _pair(prev_gm, cur_gm, *, prev_seq=104, cur_seq=105, prev_boot="boot-1",
          cur_boot="boot-1"):
    prev = _snapshot(prev_gm, sequence=prev_seq, boot_id=prev_boot)
    cur = _snapshot(cur_gm, sequence=cur_seq, boot_id=cur_boot)
    return prev, cur


class TestValidAdjacentPair(unittest.TestCase):
    def test_valid_in_gameplay_pair_passes(self) -> None:
        prev, cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=106)
        self.assertTrue(is_mode_qualified_pair(prev, cur))

    def test_required_phase_constant_is_twenty(self) -> None:
        # Guards the fixtures against the documented observed phase value.
        self.assertEqual(REQUIRED_PHASE, 20)


class TestLoadingAndEntryRejection(unittest.TestCase):
    """The core offline-supported claim: the seq99->100 loading step is excluded."""

    def test_loading_both_sides_rejected(self) -> None:
        # Both sides not-in-gameplay (phase 7): this is the seq99->100 shape.
        prev, cur = _pair(LOADING_MODE, _gm(current_phase=7, is_in_gameplay=False,
                                            is_playable=False),
                          prev_seq=99, cur_seq=100)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_entry_transition_current_side_still_loading_rejected(self) -> None:
        # previous in-gameplay, current still ramping (false/false): rejected.
        prev, cur = _pair(_gm(), LOADING_MODE, prev_seq=104, cur_seq=105)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_previous_side_not_in_gameplay_rejected(self) -> None:
        # The genuine entry step (104->105): previous loading, current true.
        prev, cur = _pair(LOADING_MODE, _gm(), prev_seq=104, cur_seq=105)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_in_gameplay_false_on_one_side_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_in_gameplay=False))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_playable_false_on_one_side_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_playable=False))
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestPausedLikeIntentionallyPasses(unittest.TestCase):
    """Paused/resumed carried the SAME tuple as in-gameplay neighbours.

    It therefore qualifies here BY DESIGN. This is a mode-qualification label,
    NOT pickup attribution and NOT a pause detector; distinguishing pause is a
    separate, unmeasured concern this predicate does not address.
    """

    def test_paused_like_identical_tuple_passes(self) -> None:
        # Paused snapshot differs from its neighbour only by timestamp/sequence;
        # the game_mode tuple is byte-identical, so the pair qualifies.
        prev, cur = _pair(_gm(), _gm(), prev_seq=162, cur_seq=163)
        self.assertTrue(is_mode_qualified_pair(prev, cur))


class TestStatusAndReason(unittest.TestCase):
    def test_status_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(status=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_status_null_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(status=None))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_status_wrong_value_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(status="partial"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_reason_present_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(reason="manager unavailable"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_reason_absent_passes(self) -> None:
        prev, cur = _pair(_gm(reason=_OMIT), _gm(reason=_OMIT))
        self.assertTrue(is_mode_qualified_pair(prev, cur))


class TestPresenceFlags(unittest.TestCase):
    def test_manager_present_false_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(manager_present=False))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_manager_present_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(manager_present=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_manager_present_truthy_int_rejected(self) -> None:
        # 1 is truthy but not a clean bool: must not be coerced to True.
        prev, cur = _pair(_gm(), _gm(manager_present=1))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_in_game_mode_present_false_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(in_game_mode_present=False))
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestTypeStrings(unittest.TestCase):
    def test_manager_type_wrong_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(manager_type="app.OtherManager"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_manager_type_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(manager_type=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_in_game_mode_type_wrong_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(in_game_mode_type="app.OtherMode"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_type_wrong_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(phase_type="app.InGameMode.OtherPhase"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_type_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(phase_type=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestTransitionAndStrictBooleans(unittest.TestCase):
    def test_transition_true_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_mode_transition_requested=True))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_transition_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_mode_transition_requested=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_is_in_gameplay_truthy_int_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_in_gameplay=1))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_is_in_gameplay_string_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_in_gameplay="true"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_is_playable_null_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(is_playable=None))
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestPhase(unittest.TestCase):
    def test_phase_wrong_value_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(current_phase=13))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_bool_true_rejected(self) -> None:
        # True == 1; must never be read as a phase number. Also != REQUIRED_PHASE.
        prev, cur = _pair(_gm(), _gm(current_phase=True))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_float_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(current_phase=20.0))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_string_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(current_phase="20"))
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_phase_missing_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(current_phase=_OMIT))
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestGameModeSectionMissingOrMalformed(unittest.TestCase):
    def test_game_mode_absent_on_current_rejected(self) -> None:
        prev, cur = _pair(_gm(), _OMIT)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_game_mode_absent_on_previous_rejected(self) -> None:
        prev, cur = _pair(_OMIT, _gm())
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_game_mode_null_rejected(self) -> None:
        prev, cur = _pair(_gm(), None)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_game_mode_not_object_rejected(self) -> None:
        prev, cur = _pair(_gm(), "ok")
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_game_mode_absent_both_sides_rejected(self) -> None:
        prev, cur = _pair(_OMIT, _OMIT)
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class TestSequenceAndBoot(unittest.TestCase):
    def test_no_previous_rejected(self) -> None:
        cur = _snapshot(_gm(), sequence=105)
        self.assertFalse(is_mode_qualified_pair(None, cur))

    def test_sequence_gap_rejected(self) -> None:
        # seq 105 -> 107 (the one real sequence_jump gap in the capture).
        prev, cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=107)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_sequence_regression_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(), prev_seq=106, cur_seq=105)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_sequence_repeat_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=105)
        self.assertFalse(is_mode_qualified_pair(prev, cur))

    def test_boot_change_rejected(self) -> None:
        prev, cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=106,
                          prev_boot="boot-1", cur_boot="boot-2")
        self.assertFalse(is_mode_qualified_pair(prev, cur))


class SharedHelperTests(unittest.TestCase):
    def test_is_strict_int(self) -> None:
        self.assertTrue(is_strict_int(0))
        self.assertTrue(is_strict_int(-7))
        self.assertFalse(is_strict_int(True))
        self.assertFalse(is_strict_int(1.0))
        self.assertFalse(is_strict_int("1"))
        self.assertFalse(is_strict_int(None))

    def test_reject_duplicate_keys(self) -> None:
        self.assertEqual(reject_duplicate_keys([("a", 1), ("b", 2)]), {"a": 1, "b": 2})
        with self.assertRaises(ValueError):
            reject_duplicate_keys([("a", 1), ("a", 2)])

        class CustomError(Exception):
            pass

        with self.assertRaises(CustomError):
            reject_duplicate_keys([("a", 1), ("a", 2)], CustomError)

    def test_is_same_boot_step(self) -> None:
        prev, cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=106)
        self.assertTrue(is_same_boot_step(prev, cur))
        skipped, skipped_cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=109)
        self.assertTrue(is_same_boot_step(skipped, skipped_cur))
        same, same_cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=105)
        self.assertFalse(is_same_boot_step(same, same_cur))
        other_boot, other_cur = _pair(_gm(), _gm(), prev_seq=105, cur_seq=106,
                                      prev_boot="boot-1", cur_boot="boot-2")
        self.assertFalse(is_same_boot_step(other_boot, other_cur))

    def test_is_mode_qualified_reads_raw(self) -> None:
        prev, _ = _pair(_gm(), _gm(), prev_seq=105, cur_seq=106)
        self.assertTrue(is_mode_qualified(prev.raw))
        self.assertFalse(is_mode_qualified({"game_mode": None}))
        self.assertFalse(is_mode_qualified(None))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
