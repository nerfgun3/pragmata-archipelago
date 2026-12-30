"""Tests for bridge.receipt_snapshot: the immutable receipt/identity snapshot."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.receipt_snapshot import ReceiptSnapshot, framed_field  # noqa: E402


def _snapshot(**overrides) -> ReceiptSnapshot:
    fields = dict(
        receipt_idx=0, item_id=9900001, location_id=5000, sender_player=2, flags=0,
        schema_version=1, game="PRAGMATA", seed="seed-1", team=0, slot="Player",
        save_attestation="save-a",
    )
    fields.update(overrides)
    return ReceiptSnapshot(**fields)


class ReceiptSnapshotTests(unittest.TestCase):
    def test_identity_carries_the_bound_identity(self):
        identity = _snapshot().identity()
        self.assertEqual(
            (identity.game, identity.seed, identity.team, identity.slot, identity.save_attestation),
            ("PRAGMATA", "seed-1", 0, "Player", "save-a"))

    def test_binding_segment_is_deterministic(self):
        self.assertEqual(_snapshot().binding_segment(), _snapshot().binding_segment())

    def test_every_field_changes_the_segment(self):
        base = _snapshot().binding_segment()
        for name, value in (("receipt_idx", 1), ("item_id", 9900002), ("location_id", 5001),
                            ("sender_player", 3), ("flags", 1), ("schema_version", 2),
                            ("game", "Other"), ("seed", "seed-2"), ("team", 1),
                            ("slot", "Other"), ("save_attestation", "save-b"),
                            ("save_attestation", None)):
            self.assertNotEqual(_snapshot(**{name: value}).binding_segment(), base, name)

    def test_framed_field_counts_utf8_bytes(self):
        self.assertEqual(framed_field("n", "abc"), "|n:3:abc")
        self.assertEqual(framed_field("n", "\u00e4"), "|n:2:\u00e4")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
