"""AttemptBinding validation (the immutable run / build / operator binding of a transport attempt).

    .venv/Scripts/python.exe -I tests/test_attempt_binding.py
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.allocation_attempts import AttemptBinding, BindingError  # noqa: E402


def _binding(**overrides) -> AttemptBinding:
    base = dict(
        operator_attestation="op-attest-xyz",
        run_token="trial-123",
        seed="34621954447743274572",
        team="0",
        slot="AcqLive",
        exe_sha256="0ab1383625f6512dd6580016e4890b0e748ca4e56ce4589db6128b2a14cde685",
        loader_sha256="cb1acc11be71184be1eb5c29ccea2db156a55eee861686b71bbc522865d2c98a",
        code_pointer_hex="0x1401B1150",
    )
    base.update(overrides)
    return AttemptBinding(**base)


class TestBindingValidation(unittest.TestCase):
    def test_well_formed_binding_validates(self) -> None:
        # validate() returns self (same object), so it chains without copying.
        b = _binding()
        self.assertIs(b.validate(), b)

    def test_empty_field_rejected(self) -> None:
        with self.assertRaises(BindingError):
            _binding(seed="").validate()

    def test_non_string_field_rejected(self) -> None:
        with self.assertRaises(BindingError):
            _binding(team=0).validate()  # type: ignore[arg-type]

    def test_bool_field_rejected_even_though_int_subclass(self) -> None:
        # A bool must not slip through as a string-ish primitive.
        with self.assertRaises(BindingError):
            _binding(slot=True).validate()  # type: ignore[arg-type]

    def test_overlong_field_rejected(self) -> None:
        with self.assertRaises(BindingError):
            _binding(run_token="x" * 5000).validate()

    def test_from_mapping_requires_exact_fields(self) -> None:
        data = {
            "operator_attestation": "op",
            "run_token": "r",
            "seed": "s",
            "team": "0",
            "slot": "sl",
            "exe_sha256": "e",
            "loader_sha256": "l",
            "code_pointer_hex": "0x1",
        }
        b = AttemptBinding.from_mapping(data)
        self.assertEqual(b.seed, "s")

    def test_from_mapping_missing_field_rejected(self) -> None:
        data = {"operator_attestation": "op"}
        with self.assertRaises(BindingError):
            AttemptBinding.from_mapping(data)

    def test_from_mapping_extra_field_rejected(self) -> None:
        data = {
            "operator_attestation": "op",
            "run_token": "r",
            "seed": "s",
            "team": "0",
            "slot": "sl",
            "exe_sha256": "e",
            "loader_sha256": "l",
            "code_pointer_hex": "0x1",
            "surprise": "nope",
        }
        with self.assertRaises(BindingError):
            AttemptBinding.from_mapping(data)

    def test_differs_from_detects_single_field_change(self) -> None:
        self.assertFalse(_binding().differs_from(_binding()))
        self.assertTrue(_binding().differs_from(_binding(seed="OTHER")))


if __name__ == "__main__":
    unittest.main()
