"""Tests for :mod:`bridge.ipc` (observer snapshot validation and reader).

Covers: malformed, partial or stale observer input never advances state; strict schema=1 validation; per-boot
sequence ordering (reset on a new boot_id).

Run:  python -I -m unittest tests.test_ipc -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.ipc import (  # noqa: E402
    ObserverReader,
    ObserverValidationError,
    validate_observer_blob,
)


def _valid_snapshot(sequence: int = 1, boot_id: str = "boot-abc", **over) -> dict:
    # Mirrors the authoritative schema=1 layout in bridge/ipc.py: tri-state
    # readiness (save_busy_ambiguous), collectibles as {known,truncated,items},
    # errors as an object/{} , sequence >= 1.
    base = {
        "schema": 1,
        "mode": "observer",
        "boot_id": boot_id,
        "sequence": sequence,
        "timestamp": 1234.5,
        "readiness": {
            "world_loaded": True,
            "in_gameplay": True,
            "transitioning": False,
            "save_busy_ambiguous": False,
        },
        "inventory": {
            "known": True,
            "resources": [
                {"id": 2227368435, "quantity": 100, "known": True},
                {"id": 42, "quantity": None, "known": False},
            ],
        },
        "scene": {
            "current_hashes": [111, 222],
            "current_id": 7,
            "dest_hashes": [],
            "transitioning": False,
        },
        "collectibles": {
            "known": True,
            "truncated": False,
            "items": [
                {"guid": "guid-1", "stage_id": 3, "item_id": 9, "got": False},
                {"guid": "guid-2", "stage_id": 3, "item_id": 10, "got": None},
            ],
        },
        "errors": [],
    }
    base.update(over)
    return base


class TestValidateBlob(unittest.TestCase):
    def test_valid_snapshot(self) -> None:
        snap = validate_observer_blob(_valid_snapshot())
        self.assertEqual(snap.schema, 1)
        self.assertEqual(snap.boot_id, "boot-abc")
        self.assertEqual(len(snap.resources), 2)
        self.assertEqual(snap.known_quantities(), {2227368435: 100})
        self.assertEqual(len(snap.collectibles), 2)
        self.assertTrue(snap.collectibles_known)
        self.assertFalse(snap.collectibles_truncated)
        self.assertIsNone(snap.collectibles[1].got)  # tri-state None preserved
        self.assertEqual(snap.errors, {})

    def test_wrong_schema_rejected(self) -> None:
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(_valid_snapshot(schema=2))

    def test_wrong_mode_rejected(self) -> None:
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(_valid_snapshot(mode="delivery"))

    def test_missing_boot_id_rejected(self) -> None:
        blob = _valid_snapshot()
        del blob["boot_id"]
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(blob)

    def test_sequence_below_one_rejected(self) -> None:
        # Sequence starts at 1 and is monotonic within a boot; 0 is invalid.
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(_valid_snapshot(sequence=0))

    def test_bool_sequence_rejected(self) -> None:
        # bool is an int subclass; must not be accepted as a sequence.
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(_valid_snapshot(sequence=True))

    def test_readiness_tristate_missing_is_unknown(self) -> None:
        # Readiness fields are tri-state: a missing key is UNKNOWN (None), not
        # an error. A present but wrong-typed value IS an error.
        blob = _valid_snapshot()
        del blob["readiness"]["save_busy_ambiguous"]
        snap = validate_observer_blob(blob)
        self.assertIsNone(snap.readiness.save_busy_ambiguous)
        blob2 = _valid_snapshot()
        blob2["readiness"]["world_loaded"] = "yes"  # wrong type
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(blob2)

    def test_known_true_requires_quantity(self) -> None:
        blob = _valid_snapshot()
        blob["inventory"]["resources"][0]["quantity"] = None  # known True + null
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(blob)

    def test_duplicate_resource_id_rejected(self) -> None:
        blob = _valid_snapshot()
        blob["inventory"]["resources"].append(
            {"id": 42, "quantity": 1, "known": True}
        )
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(blob)

    def test_collectible_bad_got_rejected(self) -> None:
        blob = _valid_snapshot()
        blob["collectibles"]["items"][0]["got"] = "yes"  # not bool/null
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(blob)

    def test_errors_object_form_accepted(self) -> None:
        snap = validate_observer_blob(_valid_snapshot(errors={"reflect_fail": 2}))
        self.assertEqual(snap.errors, {"reflect_fail": 2})

    def test_errors_bad_count_rejected(self) -> None:
        with self.assertRaises(ObserverValidationError):
            validate_observer_blob(_valid_snapshot(errors={"x": -1}))

    def test_scene_hashes_accept_ints_or_strings(self) -> None:
        # Observer owns the hash representation; both must be tolerated.
        snap_int = validate_observer_blob(
            _valid_snapshot(scene={
                "current_hashes": [1, 2], "current_id": None,
                "dest_hashes": [3], "transitioning": True,
            })
        )
        self.assertEqual(snap_int.scene_current_id, None)
        snap_str = validate_observer_blob(
            _valid_snapshot(scene={
                "current_hashes": ["a", "b"], "current_id": 5,
                "dest_hashes": [], "transitioning": False,
            })
        )
        self.assertEqual(snap_str.scene_current_hashes, ("a", "b"))


class TestObserverReader(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._dir.name, "observer.json")

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _write(self, blob) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            if isinstance(blob, str):
                fh.write(blob)
            else:
                json.dump(blob, fh)

    def test_missing_file_returns_none(self) -> None:
        reader = ObserverReader(self.path)
        self.assertIsNone(reader.poll())

    def test_partial_write_does_not_advance(self) -> None:
        reader = ObserverReader(self.path)
        self._write('{"schema": 1, "mode": "obser')  # truncated JSON
        self.assertIsNone(reader.poll())
        self.assertIsNone(reader.last)

    def test_malformed_schema_does_not_advance(self) -> None:
        reader = ObserverReader(self.path)
        self._write(_valid_snapshot(schema=9))
        self.assertIsNone(reader.poll())

    def test_accepts_valid_then_newer_sequence(self) -> None:
        reader = ObserverReader(self.path)
        self._write(_valid_snapshot(sequence=1))
        snap1 = reader.poll()
        self.assertIsNotNone(snap1)
        self.assertEqual(snap1.sequence, 1)
        self._write(_valid_snapshot(sequence=2))
        snap2 = reader.poll()
        self.assertIsNotNone(snap2)
        self.assertEqual(snap2.sequence, 2)

    def test_stale_or_equal_sequence_ignored(self) -> None:
        reader = ObserverReader(self.path)
        self._write(_valid_snapshot(sequence=5))
        self.assertIsNotNone(reader.poll())
        # Same sequence again: ignored.
        self._write(_valid_snapshot(sequence=5))
        self.assertIsNone(reader.poll())
        # Regressed sequence: ignored (keeps seq 5).
        self._write(_valid_snapshot(sequence=3))
        self.assertIsNone(reader.poll())
        self.assertEqual(reader.last.sequence, 5)

    def test_new_boot_id_resets_sequence_baseline(self) -> None:
        reader = ObserverReader(self.path)
        self._write(_valid_snapshot(sequence=9, boot_id="boot-1"))
        self.assertIsNotNone(reader.poll())
        # A restart gives a new boot_id with a low sequence; must be accepted.
        self._write(_valid_snapshot(sequence=1, boot_id="boot-2"))
        snap = reader.poll()
        self.assertIsNotNone(snap)
        self.assertEqual(snap.boot_id, "boot-2")
        self.assertEqual(snap.sequence, 1)

    def test_expected_boot_id_mismatch_ignored(self) -> None:
        reader = ObserverReader(self.path, expected_boot_id="boot-X")
        self._write(_valid_snapshot(boot_id="boot-Y"))
        self.assertIsNone(reader.poll())


if __name__ == "__main__":
    unittest.main()
