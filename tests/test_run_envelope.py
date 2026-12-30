"""Run-token envelope (bridge.run_envelope) and the RunnerHello validator.

    .venv/Scripts/python.exe -I tests/test_run_envelope.py
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.run_envelope import (  # noqa: E402
    PROTOCOL_KIND, PROTOCOL_VERSION, MailboxSchemaError, MailboxStateError, RunnerHello,
    build_run_envelope, parse_run_envelope, run_token_binds_runner,
)

RUNNER_ID = "runner-A"
RUNNER_TOKEN = "runner-token-fresh-0001"
BUILD_ID = "build-0ab13836"
RUN_STRING = "run/34621954447743274572"


def _hello_record(**overrides) -> dict:
    """A valid, JSON-serialisable runner hello record."""
    rec = {
        "protocol_version": PROTOCOL_VERSION,
        "kind": PROTOCOL_KIND,
        "role": "hello",
        "runner_id": RUNNER_ID,
        "runner_token": RUNNER_TOKEN,
        "build_id": BUILD_ID,
        "sequence": 1,
        "timestamp": 1730000000.5,
        "observations": [
            {"sequence": 1, "note": "boot"},
            {"sequence": 2, "note": "world_loaded"},
        ],
    }
    rec.update(overrides)
    return rec


class TestRunTokenEnvelope(unittest.TestCase):
    def test_build_run_token_is_a_whole_canonical_envelope(self) -> None:
        # The builder returns the WHOLE envelope; parsing it recovers every field
        # exactly, and there is no free-form prefix outside the envelope.
        rt = build_run_envelope(RUN_STRING, RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        self.assertTrue(rt.startswith("pragmata.runenv.v2"))
        self.assertEqual(
            parse_run_envelope(rt),
            {"run": RUN_STRING, "rid": RUNNER_ID, "tok": RUNNER_TOKEN, "bld": BUILD_ID},
        )
        self.assertEqual(parse_run_envelope(rt)["rid"], RUNNER_ID)
        self.assertTrue(run_token_binds_runner(rt, RUNNER_ID, RUNNER_TOKEN, BUILD_ID))

    def test_nested_tag_in_build_id_does_not_create_suffix_ambiguity(self) -> None:
        # REGRESSION (the reported defect): a prior suffix-anchored form let a field
        # value that embeds a complete inner tag forge a SECOND identity, because the
        # whole run_token then *ended with* that inner tag. Reproduce the exact shape
        # from the report -- an inner envelope embedded (with a leading separator) as
        # the outer build_id -- and assert it is NO LONGER ambiguous: only the real
        # outer identity binds; the embedded inner triple does not.
        inner = build_run_envelope("run/inner", "r", "t", "b")
        outer_bld = "prefix#" + inner
        outer = build_run_envelope("run/outer", "outer", "token", outer_bld)
        # The real outer identity binds (complete parse, exact fields).
        self.assertTrue(run_token_binds_runner(outer, "outer", "token", outer_bld))
        # The embedded inner identity must NOT bind -- the old endswith form did.
        self.assertFalse(run_token_binds_runner(outer, "r", "t", "b"))
        # And a complete parse recovers the WHOLE inner envelope as the bld field,
        # never re-interpreting it as a second record.
        self.assertEqual(parse_run_envelope(outer)["bld"], outer_bld)

    def test_nested_envelope_in_every_field_is_opaque(self) -> None:
        # A complete, well-formed inner envelope placed in EACH field in turn is
        # consumed as opaque bytes of that field; it never forges the inner identity
        # and never shifts a boundary. The outer identity (with the inner envelope as
        # that field's literal value) is the only one that binds.
        inner = build_run_envelope("run/i", "RID_I", "TOK_I", "BLD_I")
        for field in ("run", "rid", "tok", "bld"):
            parts = {"run": "run/o", "rid": "RID_O", "tok": "TOK_O", "bld": "BLD_O"}
            parts[field] = inner  # the whole inner envelope as this field's value
            outer = build_run_envelope(
                parts["run"], parts["rid"], parts["tok"], parts["bld"])
            parsed = parse_run_envelope(outer)
            self.assertEqual(parsed[field], inner, f"{field} must hold the literal inner envelope")
            # The inner identity never binds, regardless of which field hosts it.
            self.assertFalse(run_token_binds_runner(outer, "RID_I", "TOK_I", "BLD_I"))
            # The outer identity binds exactly (the hosting field's value is `inner`).
            self.assertTrue(run_token_binds_runner(
                outer, parts["rid"], parts["tok"], parts["bld"]))

    def test_repeated_identical_nested_tags_do_not_bind_inner(self) -> None:
        # The SAME inner envelope repeated several times inside build_id is still just
        # bytes of build_id; neither a single nor a repeated embedding forges it.
        inner = build_run_envelope("run/i", "RID_I", "TOK_I", "BLD_I")
        bld = inner + "##" + inner + "##" + inner
        outer = build_run_envelope("run/o", "RID_O", "TOK_O", bld)
        self.assertFalse(run_token_binds_runner(outer, "RID_I", "TOK_I", "BLD_I"))
        self.assertTrue(run_token_binds_runner(outer, "RID_O", "TOK_O", bld))
        self.assertEqual(parse_run_envelope(outer)["bld"], bld)

    def test_crafted_delimiter_field_does_not_forge_identity(self) -> None:
        # A crafted runner_id that embeds what LOOKS like the other envelope fields
        # cannot forge a different identity: the length prefix counts the crafted
        # bytes, so a complete parse recovers the crafted rid literally (not the
        # fragments it contains), and cross-binding fails.
        forged_rid = "a|tok=1:b|bld=1:c|rid=1:Z"
        rt = build_run_envelope("run/x", forged_rid, "X", "Y")
        # It binds ONLY as its own (crafted) identity, reading the whole forged_rid.
        self.assertTrue(run_token_binds_runner(rt, forged_rid, "X", "Y"))
        # It does not bind as any of the fragments the crafted value contains.
        self.assertFalse(run_token_binds_runner(rt, "a", "b", "c"))
        self.assertFalse(run_token_binds_runner(rt, "Z", "X", "Y"))

    def test_leading_garbage_before_envelope_does_not_bind(self) -> None:
        # Any byte before the scheme breaks the complete parse: a valid envelope with
        # leading garbage prepended is NOT a canonical run_token and binds nothing.
        good = build_run_envelope(RUN_STRING, RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        for lead in ("x", "#", " ", "pragmata.runenv.v2", "ÿ", "0:"):
            poisoned = lead + good
            self.assertIsNone(parse_run_envelope(poisoned), f"lead={lead!r} must not parse")
            self.assertFalse(run_token_binds_runner(poisoned, RUNNER_ID, RUNNER_TOKEN, BUILD_ID))

    def test_trailing_bytes_after_envelope_do_not_bind(self) -> None:
        # The complete-parse anchor rejects ANY leftover byte, so a valid envelope
        # with trailing content (even another full envelope) does not bind -- this is
        # exactly what the old suffix form failed to guarantee from the front.
        good = build_run_envelope(RUN_STRING, RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        other = build_run_envelope("run/2", "r2", "t2", "b2")
        for trail in ("/trailing", "#", other, "|bld=1:Z"):
            poisoned = good + trail
            self.assertIsNone(parse_run_envelope(poisoned), f"trail={trail!r} must not parse")
            self.assertFalse(run_token_binds_runner(poisoned, RUNNER_ID, RUNNER_TOKEN, BUILD_ID))
            # Nor does the trailing envelope's identity bind.
            self.assertFalse(run_token_binds_runner(poisoned, "r2", "t2", "b2"))

    def test_ambiguous_run_label_content_is_counted_not_matched(self) -> None:
        # A run_label whose text looks like the rest of an envelope is counted by its
        # byte-length prefix, so the real rid/tok/bld after it parse normally and bind.
        tricky_run = "run/x|rid=99:HACK|tok=99:HACK|bld=99:HACK"
        rt = build_run_envelope(tricky_run, RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        parsed = parse_run_envelope(rt)
        self.assertEqual(parsed["run"], tricky_run)
        self.assertEqual(parsed["rid"], RUNNER_ID)
        self.assertTrue(run_token_binds_runner(rt, RUNNER_ID, RUNNER_TOKEN, BUILD_ID))
        # The fragments inside the run_label do not bind as an identity.
        self.assertFalse(run_token_binds_runner(rt, "HACK", "HACK", "HACK"))

    def test_two_different_identities_cannot_both_bind(self) -> None:
        # A single run_token commits to AT MOST one identity: building with identity A
        # and then checking identity B (whose envelope B was stuffed into A's build_id)
        # binds only A. (Directly refutes the "both true" claim of the report.)
        env_b = build_run_envelope("run/b", "ridB", "tokB", "bldB")
        rt = build_run_envelope("run/a", "ridA", "tokA", env_b)
        bound = [
            run_token_binds_runner(rt, "ridA", "tokA", env_b),
            run_token_binds_runner(rt, "ridB", "tokB", "bldB"),
        ]
        self.assertEqual(bound, [True, False])
        self.assertEqual(sum(1 for b in bound if b), 1, "exactly one identity may bind")

    def test_unicode_fields_bind_by_byte_length(self) -> None:
        # Multi-byte identity fields frame by UTF-8 BYTE length (Lua `#` parity) and
        # round-trip through a complete parse; matching binds, a near-miss does not.
        for rid, tok, bld in (
            ("runner-é", RUNNER_TOKEN, BUILD_ID),       # Latin-1, 2-byte
            ("runner-中文", "tok-中", BUILD_ID),          # CJK, 3-byte
            ("runner-\U0001F600", RUNNER_TOKEN, "bld-\U0001F600"),  # emoji, 4-byte
        ):
            rt = build_run_envelope(RUN_STRING, rid, tok, bld)
            parsed = parse_run_envelope(rt)
            self.assertEqual((parsed["rid"], parsed["tok"], parsed["bld"]), (rid, tok, bld))
            self.assertTrue(run_token_binds_runner(rt, rid, tok, bld))
            # Dropping a code point from rid must not bind (byte-exact comparison).
            self.assertFalse(run_token_binds_runner(rt, rid[:-1], tok, bld))

    def test_non_envelope_run_token_never_binds(self) -> None:
        # A plain, non-envelope run_token (no scheme) binds no runner at all.
        for rt in ("run/no-marker-here", "", "pragmata.runenv.v1|run=1:x"):
            self.assertIsNone(parse_run_envelope(rt))
            self.assertFalse(run_token_binds_runner(rt, RUNNER_ID, RUNNER_TOKEN, BUILD_ID))

    def test_binds_runner_rejects_empty_or_bool_identity_args(self) -> None:
        # The query itself refuses a non-string / empty identity argument rather than
        # silently returning False on a malformed caller request.
        good = build_run_envelope(RUN_STRING, RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        with self.assertRaises(MailboxStateError):
            run_token_binds_runner(good, "", RUNNER_TOKEN, BUILD_ID)
        with self.assertRaises(MailboxStateError):
            run_token_binds_runner(good, RUNNER_ID, True, BUILD_ID)

    def test_build_run_token_rejects_empty_or_bool_fields(self) -> None:
        with self.assertRaises(MailboxStateError):
            build_run_envelope("", RUNNER_ID, RUNNER_TOKEN, BUILD_ID)
        with self.assertRaises(MailboxStateError):
            build_run_envelope(RUN_STRING, RUNNER_ID, True, BUILD_ID)


class TestRunnerHello(unittest.TestCase):
    def test_valid_hello(self) -> None:
        h = RunnerHello.validate(_hello_record())
        self.assertEqual((h.runner_id, h.runner_token, h.build_id, h.sequence), (RUNNER_ID, RUNNER_TOKEN, BUILD_ID, 1))
        self.assertEqual([o["note"] for o in h.observations], ["boot", "world_loaded"])

    def test_bad_hello_refused(self) -> None:
        bad = [
            _hello_record(protocol_version=True),        # True == 1 in Python
            _hello_record(protocol_version=2.0),
            _hello_record(protocol_version=PROTOCOL_VERSION + 1),
            _hello_record(kind="other"),
            _hello_record(role="request"),
            _hello_record(runner_id=""),
            _hello_record(sequence=0),
            _hello_record(timestamp=float("nan")),
            _hello_record(observations=[{"sequence": 2, "note": "a"}, {"sequence": 2, "note": "b"}]),
            _hello_record(observations="boot"),
        ]
        for rec in bad:
            with self.subTest(rec=rec), self.assertRaises(MailboxSchemaError):
                RunnerHello.validate(rec)
        with self.assertRaises(MailboxSchemaError):
            RunnerHello.validate([])


if __name__ == "__main__":
    unittest.main()
