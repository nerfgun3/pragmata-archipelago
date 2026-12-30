"""Tests for bridge.grant_descriptors: the fixed descriptors, the family table, the
strict JSON reader and the length framing."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.grant_descriptors import (  # noqa: E402
    GRANT_DESCRIPTOR,
    MAX_FILE_BYTES,
    UPGRADE_COMPONENT_DESCRIPTOR,
    GrantDescriptor,
    GrantSchemaError,
    framed_tag,
    grant_descriptor_for_item,
    is_supported_grant_item,
    read_capped_json,
)


class FixedDescriptorTests(unittest.TestCase):
    def test_lunafilament_descriptor_values(self):
        d = GRANT_DESCRIPTOR
        self.assertEqual(d.ap_item_id, 9900001)
        self.assertEqual(d.inventory_resource_id, 2227368435)  # Lunafilament
        self.assertEqual(d.quantity, 100)
        self.assertEqual(d.method_name, "acquireInventoryItemMain")
        self.assertEqual(
            d.method_param_types,
            ("System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions"))
        self.assertEqual(d.method_return_type, "System.Void")
        self.assertEqual(d.options_proposal, "nil")
        self.assertIs(d.options_tested, False)

    def test_upgrade_component_descriptor_is_a_separate_item(self):
        self.assertNotEqual(GRANT_DESCRIPTOR.inventory_resource_id, 187746965)
        self.assertEqual(UPGRADE_COMPONENT_DESCRIPTOR.inventory_resource_id, 187746965)
        self.assertEqual(grant_descriptor_for_item(9900002), UPGRADE_COMPONENT_DESCRIPTOR)
        self.assertEqual(grant_descriptor_for_item(9900001), GRANT_DESCRIPTOR)

    def test_unknown_item_is_refused(self):
        self.assertFalse(is_supported_grant_item(12345))
        with self.assertRaises(GrantSchemaError):
            grant_descriptor_for_item(12345)

    def test_framed_tag_counts_utf8_bytes(self):
        self.assertEqual(framed_tag("t", "abc"), "|t#3:abc")
        self.assertEqual(framed_tag("t", "\u00e4"), "|t#2:\u00e4")

    def test_descriptor_round_trips_through_its_record(self):
        for d in (GRANT_DESCRIPTOR, UPGRADE_COMPONENT_DESCRIPTOR):
            self.assertEqual(GrantDescriptor.validate_record(d.to_record(), "d"), d)


class ReaderAndDescriptorStrictnessTests(unittest.TestCase):

    def test_duplicate_keys_rejected(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "x.json"
        p.write_text('{"a": 1, "a": 2}', encoding="utf-8")
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_non_finite_rejected(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "x.json"
        p.write_text('{"a": NaN}', encoding="utf-8")
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_oversize_rejected(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "x.json"
        p.write_text("{" + " " * (MAX_FILE_BYTES + 10) + "}", encoding="utf-8")
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_descriptor_record_overflow_quantity_refused(self):
        rec = GRANT_DESCRIPTOR.to_record()
        rec["quantity"] = 10 ** 40  # a huge integer != 100
        with self.assertRaises(GrantSchemaError):
            GrantDescriptor.validate_record(rec, "desc")

    def test_descriptor_extra_field_refused(self):
        rec = GRANT_DESCRIPTOR.to_record()
        rec["extra"] = "x"
        with self.assertRaises(GrantSchemaError):
            GrantDescriptor.validate_record(rec, "desc")

    def test_descriptor_bool_quantity_refused(self):
        rec = GRANT_DESCRIPTOR.to_record()
        rec["quantity"] = True  # bool is not an int
        with self.assertRaises(GrantSchemaError):
            GrantDescriptor.validate_record(rec, "desc")

    def test_reader_rejects_overflow_float_literal(self):
        # A numeric literal that overflows to +inf is NOT a NaN/Infinity token, so
        # parse_constant does not fire; the parse_float hook must reject it as non-finite
        # rather than let an inf slip into the decoded value.
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "ovf.json"
        p.write_text('{"a": 1e400}', encoding="utf-8")
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_reader_rejects_negative_overflow_float_literal(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "neg.json"
        p.write_text('{"a": -1e400}', encoding="utf-8")
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_reader_accepts_finite_float(self):
        # A finite float still decodes normally (the overflow guard is not over-broad).
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "fin.json"
        p.write_text('{"a": 1.5e10}', encoding="utf-8")
        self.assertEqual(read_capped_json(str(p)), {"a": 1.5e10})

    def test_reader_rejects_deeply_nested_arrays(self):
        # A deeply-nested document exhausts the JSON decoder's recursion; that
        # RecursionError is not a JSONDecodeError and must be converted to a schema
        # refusal (fail closed) rather than escape uncaught. The depth fits the byte cap.
        depth = 20000
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "deep.json"
        p.write_text("[" * depth + "]" * depth, encoding="utf-8")
        self.assertLessEqual(p.stat().st_size, MAX_FILE_BYTES)
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_reader_rejects_deeply_nested_objects(self):
        depth = 5000
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "deepobj.json"
        p.write_text('{"a":' * depth + "1" + "}" * depth, encoding="utf-8")
        self.assertLessEqual(p.stat().st_size, MAX_FILE_BYTES)
        with self.assertRaises(GrantSchemaError):
            read_capped_json(str(p))

    def test_reader_accepts_modest_nesting(self):
        # Ordinary, shallow nesting is unaffected by the recursion guard.
        tmp = pathlib.Path(tempfile.mkdtemp())
        p = tmp / "ok.json"
        p.write_text("[" * 50 + "1" + "]" * 50, encoding="utf-8")
        self.assertIsNotNone(read_capped_json(str(p)))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
