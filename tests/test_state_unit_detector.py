"""Tests for bridge.state_units (strict parser) and bridge.state_unit_detector.

Synthetic snapshots go through the REAL IPC parser. Journal tests use a fresh
temp-dir Journal only.

    .venv/Scripts/python.exe -I tests/test_state_unit_detector.py
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace as dataclasses_replace
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.ipc import validate_observer_blob  # noqa: E402
from bridge.journal import AcceptedEventConflict, CheckState, Journal  # noqa: E402
from bridge.stage_guid_binding import EVENT_DOMAIN_TAG as STAGE_DOMAIN  # noqa: E402
from bridge.state_unit_detector import (  # noqa: E402
    AUTO_SEND, BASELINE_SCHEMA, EVENT_DOMAIN_TAG, PARK, PARK_KIND, SKIPPED_STALE_BLOCK,
    SKIPPED_UNTRUSTED_CURRENT, SKIPPED_WATCH_LIST_MISMATCH, UNBOUND_FLIP_KIND,
    BaselineError, Decision, NotParkedError, ParkedLocationMismatch, StepResult, apply_step,
    capture_baseline, decide_step, event_key_for, known_sets, load_baseline,
    quarantine_unbound_flips, release_parked, validate_bindings, write_baseline,
)
from bridge.state_units import (  # noqa: E402
    GIFT_MASK, MAX_UNITS, SCHEMA, SHARED_HASH_FLAG, StateUnitsError, binding_key, block_from_snapshot,
    load_watch_mapping, parse_state_units, unit_of,
)
from tests.test_snapshot_checks import IN_GAMEPLAY_MODE, LOADING_MODE  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAPPING = os.path.join(REPO, "data", "state_units_watch.json")
SCOPE = "test-scope-state-units"
SHARED = 1319144301   # one archive hash, 12 physically distinct data logs
_OMIT = object()

W, L, K, U = 1000, 2000, 3000, 4000   # weapon, data log, key item, unbound
MASKS = {W: 0x80, L: 0x01, K: 0x80, U: 0x80}
BINDINGS = {W: 990001, L: 990002, K: 990003}
BASE = {W: 0, L: 0x20, K: 0, U: 0}


def _block(units, *, known=True, version=1, read_sequence=1):
    return {"schema": SCHEMA, "known": known, "version": version if known else None,
            "read_sequence": read_sequence,
            "units": [{"hash": h, "bits": (b if known else None)} for h, b in sorted(units.items())]}


def _snap(units=None, *, seq, boot="boot-1", gm=None, block=None, **kw):
    """Snapshot ``seq``; a generated block is FRESH (read_sequence = seq) unless overridden."""
    kw.setdefault("read_sequence", seq)
    blob = {"schema": 1, "mode": "observer", "boot_id": boot, "sequence": seq, "timestamp": 0,
            "readiness": {}, "inventory": {"known": True, "resources": []},
            "scene": {"current_hashes": []}, "collectibles": {"known": True, "items": []},
            "errors": []}
    if gm is None:
        blob["game_mode"] = copy.deepcopy(IN_GAMEPLAY_MODE)
    elif gm is not _OMIT:
        blob["game_mode"] = gm
    if block is None:
        blob["state_units"] = _block({**BASE, **(units or {})}, **kw)
    elif block is not _OMIT:
        blob["state_units"] = block
    return validate_observer_blob(blob)


def _decide(prev, cur, *, baseline=frozenset(), accepted=frozenset(), parked=frozenset(), **kw):
    return decide_step(prev, cur, masks=MASKS, bindings=BINDINGS, baseline=baseline,
                       accepted=accepted, parked=parked, **kw)


def _only(step):
    assert len(step.decisions) == 1, step.decisions
    return step.decisions[0].action, step.decisions[0].reason


class TestParser(unittest.TestCase):
    def test_valid_known_and_unknown(self):
        b = parse_state_units(_block({1: 0x80, 2: None}))
        self.assertEqual((b.known, b.version, b.bits_map()), (True, 1, {1: 0x80, 2: None}))
        u = parse_state_units(_block({1: 5}, known=False))
        self.assertEqual((u.known, u.version, u.bits_map()), (False, None, {1: None}))

    def test_strict_rejections(self):
        good = _block({1: 1, 2: 2})
        self.assertEqual(parse_state_units(good).read_sequence, 1)
        bad = []
        for mutate in (
            lambda d: d.update(extra=1),
            lambda d: d.update(schema="pragmata.state_units/1"),
            lambda d: d.pop("read_sequence"),
            lambda d: d.update(read_sequence=None),
            lambda d: d.update(read_sequence=0),
            lambda d: d.update(read_sequence=True),
            lambda d: d.update(read_sequence=1.0),
            lambda d: d.update(read_sequence=2**53),
            lambda d: d.update(known=1),
            lambda d: d.update(version=None),
            lambda d: d.update(version=True),
            lambda d: d.update(version=-1),
            lambda d: d["units"].reverse(),
            lambda d: d["units"].append(dict(d["units"][-1])),
            lambda d: d["units"][0].update(hash=True),
            lambda d: d["units"][0].update(hash=2**32),
            lambda d: d["units"][0].update(bits=-1),
            lambda d: d["units"][0].update(bits=1.0),
            lambda d: d["units"][0].update(extra=0),
            lambda d: d.update(known=False),          # version not null
            lambda d: d.update(known=False, version=None),  # bits not null
            lambda d: d.update(units={}),
        ):
            d = copy.deepcopy(good)
            mutate(d)
            bad.append(d)
        bad.append(_block({i: 0 for i in range(MAX_UNITS + 1)}))
        for d in bad:
            with self.subTest(d=str(d)[:80]):
                with self.assertRaises(StateUnitsError):
                    parse_state_units(d)

    def test_block_from_snapshot_fails_closed(self):
        self.assertIsNone(block_from_snapshot(_snap(seq=1, block=_OMIT)))
        self.assertIsNone(block_from_snapshot(_snap(seq=1, block={"schema": SCHEMA})))
        self.assertIsNone(block_from_snapshot(None))

    def test_generated_mapping_loads(self):
        masks, bindings = load_watch_mapping(MAPPING)
        with open(MAPPING, encoding="utf-8") as fh:
            mapping = json.load(fh)
        units = mapping["units"]
        extra = sum(len(u.get("extra_bindings", [])) for u in units)
        self.assertEqual(len(masks), len(units) + extra)
        self.assertEqual(len(bindings), sum(u["ap_location_id"] is not None for u in units) + extra)
        self.assertEqual(validate_bindings(bindings, masks), bindings)
        self.assertEqual(set(masks.values()), {0x80, 0x01, 0x02, 0xFFFFFFFF, GIFT_MASK})
        gift = [k for k in masks if k > 0xFFFFFFFF]
        self.assertEqual(len(gift), extra)
        self.assertTrue(all(masks[k] == GIFT_MASK and unit_of(k) in masks for k in gift))
        self.assertIn(binding_key(1591402201, GIFT_MASK), bindings)   # Basketball: key_item 0x80 + hand-in 0x200
        shared = [u["hash"] for u in mapping["units"] if SHARED_HASH_FLAG in u["flags"]]
        self.assertIn(SHARED, shared)
        self.assertTrue(all(h in masks and h not in bindings for h in shared))
        research = os.path.join(REPO, "data", "state_units_research.json")  # the catalog rows per unit: developer file
        if os.path.isfile(research):
            with open(research, encoding="utf-8") as fh:
                rows = next(u for u in json.load(fh)["units"] if u["hash"] == SHARED)["locations"]
        else:
            return
        self.assertEqual(sum(1 for r in rows if r["role"] == SHARED_HASH_FLAG), 12)

    def test_loader_rejects_bound_shared_hash(self):
        with open(MAPPING, encoding="utf-8") as fh:
            mapping = json.load(fh)
        for u in mapping["units"]:
            if u["hash"] == SHARED:
                u["ap_location_id"] = 990999
        with self.assertRaises(StateUnitsError):
            load_watch_mapping(mapping)


class TestDecideStep(unittest.TestCase):
    def test_single_flip_auto_per_mask(self):
        for h, bits in ((W, 0x80), (L, 0x21), (K, 0x81)):
            with self.subTest(hash=h):
                step = _decide(_snap(seq=10), _snap({h: bits}, seq=11))
                self.assertEqual(_only(step), (AUTO_SEND, "auto"))
                self.assertEqual(step.decisions[0].ap_location_id, BINDINGS[h])
                self.assertEqual((step.flip_count, step.changed_unit_count), (1, 1))

    def test_two_flips_auto_three_changes_bulk(self):
        step = _decide(_snap(seq=10), _snap({W: 0x80, L: 0x21}, seq=11))
        self.assertEqual([d.action for d in step.decisions], [AUTO_SEND, AUTO_SEND])
        step = _decide(_snap(seq=10), _snap({W: 0x80, L: 0x21, U: 0x80}, seq=11))
        self.assertEqual({(d.action, d.reason) for d in step.decisions}, {(PARK, "bulk_change")})
        self.assertTrue(step.bulk)
        self.assertFalse(step.discontinuity)

    def _log_step(self, n, *, extra=None, version=1):
        # n archive/log units (bit 0), the last one unbound; prev -> cur flips them all
        hs = {7000 + i: 0 for i in range(n)}
        masks = {**MASKS, **{h: 0x01 for h in hs}}
        binds = {**BINDINGS, **{h: 880000 + i for i, h in enumerate(hs) if i < n - 1}}
        pb = _block({**BASE, **hs}, read_sequence=10)
        cb = _block({**BASE, **{h: 1 for h in hs}, **(extra or {})}, version=version, read_sequence=11)
        return decide_step(_snap(seq=10, block=pb), _snap(seq=11, block=cb), masks=masks,
                           bindings=binds, baseline=frozenset(), accepted=frozenset(),
                           parked=frozenset())

    def test_small_log_burst_without_discontinuity_is_accepted(self):
        step = self._log_step(3)
        self.assertEqual([d.action for d in step.decisions], [AUTO_SEND, AUTO_SEND])
        self.assertFalse(step.bulk)
        self.assertEqual(len(step.unbound_flips), 1)

    def test_log_burst_with_discontinuity_parks(self):
        step = self._log_step(3, extra={L: 0x00})  # a mask bit cleared elsewhere
        self.assertEqual({d.action for d in step.decisions}, {PARK})
        step = self._log_step(3, version=2)  # version jump = discontinuity
        self.assertEqual({d.reason for d in step.decisions}, {"state_discontinuity"})

    def _stamp_step(self, *, stamp_units, version=1):
        C, T = 7100, 7101   # stamp cell, bingo tier (bit 0); W is the unrelated reward unit
        masks = {**MASKS, C: 0x01, T: 0x01}
        binds = {**BINDINGS, C: 880100, T: 880101}
        pb = _block({**BASE, C: 0, T: 0}, read_sequence=10)
        cb = _block({**BASE, C: 1, T: 1, W: 0x80}, version=version, read_sequence=11)
        return decide_step(_snap(seq=10, block=pb), _snap(seq=11, block=cb), masks=masks,
                           bindings=binds, baseline=frozenset(), accepted=frozenset(),
                           parked=frozenset(), stamp_units=stamp_units)

    def test_stamp_burst_cell_tier_reward_sends_bound_rows(self):
        self.assertTrue(self._stamp_step(stamp_units=frozenset()).bulk)  # without exemption
        step = self._stamp_step(stamp_units=frozenset({7100}))
        self.assertFalse(step.bulk)
        self.assertEqual({d.action for d in step.decisions}, {AUTO_SEND})
        self.assertEqual(len(step.decisions), 3)

    def test_stamp_burst_with_discontinuity_parks(self):
        step = self._stamp_step(stamp_units=frozenset({7100}), version=2)
        self.assertEqual({d.reason for d in step.decisions}, {"state_discontinuity"})

    def test_live34_sweep242_logs_with_companion_bits_accepted(self):
        # three logs flipped 0->33, 0->5, 0->5 in one sample (bit 0 plus
        # companion bits). They must count as log-only, not bulk.
        hs = {2020771643: 33, 2000522881: 5, 4081737981: 5}
        masks = {**MASKS, **{h: 0x01 for h in hs}}
        binds = {**BINDINGS, **{h: 880000 + i for i, h in enumerate(hs)}}
        pb = _block({**BASE, **{h: 0 for h in hs}}, read_sequence=10)
        cb = _block({**BASE, **hs}, read_sequence=11)
        step = decide_step(_snap(seq=10, block=pb), _snap(seq=11, block=cb), masks=masks,
                           bindings=binds, baseline=frozenset(), accepted=frozenset(),
                           parked=frozenset())
        self.assertFalse(step.bulk)
        self.assertEqual([d.action for d in step.decisions], [AUTO_SEND] * 3)

    def test_log_burst_with_dropped_bit_is_not_log_only(self):
        pb = _block({**BASE, 7001: 0x03, 7002: 0, 7003: 0, 7004: 0}, read_sequence=10)
        cb = _block({**BASE, 7001: 0x01, 7002: 1, 7003: 1, 7004: 1}, read_sequence=11)
        masks = {**MASKS, **{h: 0x01 for h in (7001, 7002, 7003, 7004)}}
        step = decide_step(_snap(seq=10, block=pb), _snap(seq=11, block=cb), masks=masks,
                           bindings=BINDINGS, baseline=frozenset(), accepted=frozenset(),
                           parked=frozenset())
        self.assertTrue(step.bulk)

    def test_76_log_units_still_bulk_parked(self):
        step = self._log_step(76)
        self.assertTrue(step.bulk)
        self.assertEqual({(d.action, d.reason) for d in step.decisions}, {(PARK, "bulk_change")})
        self.assertTrue(self._log_step(7).bulk)
        self.assertFalse(self._log_step(6).bulk)

    def test_version_change_parks_by_default(self):
        step = _decide(_snap(seq=10), _snap({W: 0x80}, seq=11, version=2))
        self.assertEqual(_only(step), (PARK, "state_discontinuity"))
        self.assertTrue(step.version_changed and step.discontinuity)
        step = _decide(_snap(seq=10), _snap({W: 0x80}, seq=11, version=2),
                       park_on_version_change=False)
        self.assertEqual(_only(step), (AUTO_SEND, "auto"))
        self.assertTrue(step.version_changed)
        self.assertFalse(step.discontinuity)
        with self.assertRaises(ValueError):
            _decide(_snap(seq=10), _snap(seq=11), park_on_version_change=1)

    def test_version_jump_plus_mass_change_is_discontinuity(self):
        for flag in (True, False):
            step = _decide(_snap(seq=10), _snap({W: 0x80, L: 0x21, U: 0x80}, seq=11, version=9),
                           park_on_version_change=flag)
            self.assertEqual({d.reason for d in step.decisions}, {"state_discontinuity"})

    def test_discontinuities(self):
        prev = _snap(seq=10)
        cases = {
            "mask_cleared": _snap(seq=11, block=_block({**BASE, W: 0x80, L: 0x00}, read_sequence=11)),
            "to_null": _snap(seq=11, block=_block({**BASE, W: 0x80, U: None}, read_sequence=11)),
            "unit_added": _snap(seq=11, block=_block({**BASE, W: 0x80, 5555: 0}, read_sequence=11)),
        }
        prev_l = _snap({L: 0x21}, seq=10)
        for name, cur in cases.items():
            with self.subTest(case=name):
                p = prev_l if name == "mask_cleared" else prev
                step = _decide(p, cur)
                self.assertEqual(_only(step), (PARK, "state_discontinuity"))
                self.assertTrue(step.discontinuity)

    def test_not_mode_qualified(self):
        unknown_prev = _snap(seq=10, known=False)
        for prev, cur in (
            (None, _snap({W: 0x80}, seq=11)),
            (_snap(seq=10, gm=LOADING_MODE), _snap({W: 0x80}, seq=11)),
            (_snap(seq=10), _snap({W: 0x80}, seq=11, gm=_OMIT)),
            (_snap(seq=9), _snap({W: 0x80}, seq=11)),
            (_snap(seq=10, boot="boot-0"), _snap({W: 0x80}, seq=11)),
            (unknown_prev, _snap({W: 0x80}, seq=11)),
            (_snap(seq=10, block=_OMIT), _snap({W: 0x80}, seq=11)),
        ):
            with self.subTest(prev=prev and prev.sequence):
                self.assertEqual(_only(_decide(prev, cur)), (PARK, "not_mode_qualified"))

    def test_no_observed_transition_and_exclusions(self):
        prev, cur = _snap({W: 0x80}, seq=10), _snap({W: 0x80}, seq=11)
        self.assertEqual(_only(_decide(prev, cur)), (PARK, "no_observed_transition"))
        for kw in ({"baseline": {W}}, {"accepted": {W}}, {"parked": {W}}):
            with self.subTest(kw=kw):
                self.assertEqual(_decide(_snap(seq=10), _snap({W: 0x80}, seq=11), **kw).decisions, ())

    def test_non_mask_bit_change_decides_nothing(self):
        step = _decide(_snap(seq=10), _snap({L: 0x22}, seq=11))
        self.assertEqual((step.decisions, step.changed_unit_count, step.flip_count), ((), 1, 0))

    def test_unbound_flip_counts_but_decides_nothing(self):
        step = _decide(_snap(seq=10), _snap({U: 0x80}, seq=11))
        self.assertEqual((step.decisions, step.flip_count), ((), 1))
        self.assertEqual((step.unbound_flips, step.unbound_flip_count), ((U,), 1))
        step = _decide(_snap(seq=10), _snap({U: 0x80, W: 0x80}, seq=11))
        self.assertEqual((_only(step), step.unbound_flips), ((AUTO_SEND, "auto"), (U,)))

    def test_ability_any_bit_flip_is_logged_unbound_never_sent(self):
        from bridge.state_units import ANY_MASK
        ab = 5000
        masks = {**MASKS, ab: ANY_MASK}
        kw = dict(masks=masks, bindings=BINDINGS, baseline=frozenset(), accepted=frozenset(),
                  parked=frozenset())
        for bit in (0x01, 0x40, 0x80000000):   # the real ability bit is unknown: any nonzero counts
            step = decide_step(_snap({ab: 0}, seq=10), _snap({ab: bit}, seq=11), **kw)
            self.assertEqual((step.decisions, step.unbound_flips, step.flip_count), ((), (ab,), 1))
        step = decide_step(_snap({ab: 1}, seq=10), _snap({ab: 3}, seq=11), **kw)  # nonzero -> other nonzero
        self.assertEqual(step.unbound_flips, (ab,))
        step = decide_step(_snap({ab: 1}, seq=10), _snap({ab: 0}, seq=11), **kw)  # nonzero -> 0: discontinuity
        self.assertEqual((step.unbound_flips, step.discontinuity), ((), True))
        # alongside a bound pickup it never blocks or becomes one
        step = decide_step(_snap({ab: 0}, seq=10), _snap({ab: 2, W: 0x80}, seq=11), **kw)
        self.assertEqual(([d.action for d in step.decisions], step.unbound_flips), ([AUTO_SEND], (ab,)))
        with self.assertRaises(ValueError):
            validate_bindings({ab: 990009}, masks)

    def test_shared_hash_flip_is_never_sent(self):
        """Generated mapping: any of the 12 logs behind SHARED flips one unit -> no send."""
        masks, bindings = load_watch_mapping(MAPPING)
        self.assertNotIn(SHARED, bindings)
        base = {unit_of(h): 0 for h in masks}   # masks keys include extra binding keys (3.8)

        def snap(units, seq):
            return _snap(seq=seq, block=_block(units, read_sequence=seq))

        step = decide_step(snap(base, 1), snap({**base, SHARED: 0x01}, 2), masks=masks,
                           bindings=bindings, baseline=frozenset(), accepted=frozenset(),
                           parked=frozenset())
        self.assertEqual((step.decisions, step.unbound_flips, step.flip_count), ((), (SHARED,), 1))

    def test_stale_block_skips(self):
        fresh_prev, fresh_cur = _snap(seq=10), _snap({W: 0x80}, seq=11)
        for prev, cur in (
            (fresh_prev, _snap({W: 0x80}, seq=11, read_sequence=10)),      # re-emitted current
            (_snap(seq=10, read_sequence=9), fresh_cur),                   # re-emitted previous
            (_snap(seq=10, read_sequence=11), fresh_cur),                  # read_sequence ahead
            (_snap(seq=10, known=False, read_sequence=9), fresh_cur),      # stale unknown previous
        ):
            with self.subTest(prev=prev.sequence):
                step = _decide(prev, cur)
                self.assertEqual((step.skipped, step.decisions), (SKIPPED_STALE_BLOCK, ()))
        self.assertEqual(_only(_decide(fresh_prev, fresh_cur)), (AUTO_SEND, "auto"))

    def test_watch_list_mismatch_skips(self):
        no_l = {W: 0, K: 0, U: 0}
        for prev, cur in (
            (_snap(seq=10), _snap(seq=11, block=_block({**no_l, W: 0x80}, read_sequence=11))),
            (_snap(seq=10, block=_block(no_l, read_sequence=10)), _snap({W: 0x80}, seq=11)),
            (_snap(seq=10, block=_block(no_l, read_sequence=10)),
             _snap(seq=11, block=_block({**no_l, W: 0x80}, read_sequence=11))),
            (_snap(seq=10, block=_block({W: 0, L: 0}, known=False, read_sequence=10)),
             _snap({W: 0x80}, seq=11)),
        ):
            step = _decide(prev, cur)
            self.assertEqual((step.skipped, step.decisions), (SKIPPED_WATCH_LIST_MISMATCH, ()))
        # An UNBOUND hash missing is the ordinary unit_removed discontinuity, not a skip.
        step = _decide(_snap(seq=10), _snap(seq=11, block=_block({W: 0x80, L: 0x20, K: 0},
                                                                 read_sequence=11)))
        self.assertEqual(_only(step), (PARK, "state_discontinuity"))

    def test_untrusted_current_skips(self):
        for cur in (_snap({W: 0x80}, seq=11, known=False), _snap(seq=11, block=_OMIT),
                    _snap(seq=11, block={"schema": SCHEMA, "known": True})):
            step = _decide(_snap(seq=10), cur)
            self.assertEqual((step.skipped, step.decisions), (SKIPPED_UNTRUSTED_CURRENT, ()))

    def test_binding_validation(self):
        with self.assertRaises(ValueError):
            validate_bindings({W: 1, L: 1}, MASKS)
        with self.assertRaises(ValueError):
            validate_bindings({7: 1}, MASKS)
        with self.assertRaises(ValueError):
            decide_step(None, _snap(seq=1), masks={W: 0x40}, bindings={}, baseline=set(),
                        accepted=set(), parked=set())


class TestJournalAdapter(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.journal = Journal(os.path.join(self._dir.name, "test-journal.sqlite3"))

    def tearDown(self):
        self.journal.close()
        self._dir.cleanup()

    def apply(self, step, seq=11):
        return apply_step(self.journal, SCOPE, step, BINDINGS, MASKS, boot_id="boot-1", sequence=seq)

    def test_auto_is_idempotent_and_pending(self):
        step = _decide(_snap(seq=10), _snap({W: 0x80}, seq=11))
        self.assertEqual(self.apply(step)["auto_new"], 1)
        self.assertEqual(self.apply(step)["auto_repeat"], 1)
        self.assertEqual(self.journal.check_state(990001), CheckState.PENDING)
        self.assertEqual(self.journal.accepted_event_count(), 1)
        self.assertEqual(known_sets(self.journal, SCOPE, BINDINGS, MASKS), (frozenset({W}), frozenset()))

    def test_park_is_sticky_and_releasable(self):
        park = _decide(None, _snap({W: 0x80}, seq=11))
        self.assertEqual(self.apply(park)["park_new"], 1)
        self.assertEqual(self.apply(park)["park_existing"], 1)
        entry = self.journal.quarantine_entries()[0]
        self.assertEqual(entry["kind"], PARK_KIND)
        detail = json.loads(entry["detail"])
        self.assertEqual((detail["hash"], detail["mask"], detail["reason"]), (W, 0x80, "not_mode_qualified"))
        accepted, parked = known_sets(self.journal, SCOPE, BINDINGS, MASKS)
        self.assertEqual(parked, frozenset({W}))
        # A stale AUTO step for the parked hash is blocked, not accepted.
        auto = _decide(_snap(seq=10), _snap({W: 0x80}, seq=11))
        self.assertEqual(self.apply(auto)["auto_blocked_parked"], 1)
        self.assertEqual(self.journal.accepted_event_count(), 0)
        # Sticky in decide_step too once the caller folds the parked set in.
        self.assertEqual(_decide(_snap(seq=10), _snap({W: 0x80}, seq=11), parked=parked).decisions, ())
        with self.assertRaises(ParkedLocationMismatch):
            release_parked(self.journal, SCOPE, W, {W: 990009}, MASKS, operator_note="x")
        self.assertTrue(release_parked(self.journal, SCOPE, W, BINDINGS, MASKS, operator_note="ok"))
        with self.assertRaises(NotParkedError):
            release_parked(self.journal, SCOPE, W, BINDINGS, MASKS, operator_note="ok")
        with self.assertRaises(NotParkedError):
            release_parked(self.journal, SCOPE, L, BINDINGS, MASKS, operator_note="ok")

    def test_inconsistent_batch_writes_nothing(self):
        good = Decision(L, 990002, AUTO_SEND, "auto")
        bad_steps = (
            StepResult(None, (good, Decision(W, 990001, AUTO_SEND, "auto")), True, True, True, bulk=True),
            StepResult(None, (good, Decision(W, 123, PARK, "bulk_change")), True, True, True),
            StepResult(None, (good, Decision(W, 990001, PARK, "nope")), True, True, True),
            StepResult(None, (good, good), True, True, True),
        )
        for step in bad_steps:
            with self.assertRaises(ValueError):
                self.apply(step)
        self.assertEqual((self.journal.accepted_event_count(), self.journal.quarantine_entries()), (0, []))

    def test_conflicting_accepted_location_raises(self):
        self.journal.accept_event_and_mark_pending(event_key_for(SCOPE, W), 777)
        step = _decide(_snap(seq=10), _snap({W: 0x80}, seq=11))
        with self.assertRaises(AcceptedEventConflict):
            self.apply(step)

    def test_unbound_flip_quarantine_is_review_only(self):
        step = _decide(_snap(seq=10), _snap({U: 0x80}, seq=11))
        self.assertEqual((step.decisions, set(self.apply(step).values())), ((), {0}))  # nothing sent
        q = lambda s, seq=11: quarantine_unbound_flips(  # noqa: E731
            self.journal, SCOPE, s, BINDINGS, MASKS, boot_id="boot-1", sequence=seq)
        self.assertEqual(q(step), {"unbound_new": 1, "unbound_existing": 0})
        self.assertEqual(q(step), {"unbound_new": 0, "unbound_existing": 1})
        entries = self.journal.quarantine_entries()
        self.assertEqual([e["kind"] for e in entries], [UNBOUND_FLIP_KIND])
        detail = json.loads(entries[0]["detail"])
        self.assertEqual((detail["hash"], detail["mask"], detail["qualified"]), (U, 0x80, True))
        self.assertNotIn("ap_location_id", detail)
        self.assertEqual(self.journal.accepted_event_count(), 0)
        self.assertEqual(known_sets(self.journal, SCOPE, BINDINGS, MASKS), (frozenset(), frozenset()))
        with self.assertRaises(NotParkedError):
            release_parked(self.journal, SCOPE, U, BINDINGS, MASKS, operator_note="x")
        forged = dataclasses_replace(step, unbound_flips=(W,))
        with self.assertRaises(ValueError):
            q(forged)
        self.assertEqual(len(self.journal.quarantine_entries()), 1)

    def test_event_domain_is_distinct(self):
        key = json.loads(event_key_for(SCOPE, W))
        self.assertEqual(key, {"domain": EVENT_DOMAIN_TAG, "scope": SCOPE, "hash": W})
        self.assertNotEqual(EVENT_DOMAIN_TAG, STAGE_DOMAIN)
        self.assertEqual(PARK_KIND, "pragmata.state_unit_parked/1")


EM = 5000                                   # one Earth Memory unit, two bound masks
GK = binding_key(EM, GIFT_MASK)
EM_MASKS = {**MASKS, EM: 0x80, GK: GIFT_MASK}
EM_BINDINGS = {**BINDINGS, EM: 990010, GK: 990011}


class TestExtraBindings(unittest.TestCase):
    """Catalog 3.8: two bindings on one hash (pickup 0x80, REM gift hand-in 0x200)."""

    def decide(self, prev, cur, **kw):
        kw.setdefault("baseline", frozenset())
        kw.setdefault("accepted", frozenset())
        kw.setdefault("parked", frozenset())
        return decide_step(prev, cur, masks=EM_MASKS, bindings=EM_BINDINGS, **kw)

    def test_each_mask_decides_its_own_location(self):
        self.assertEqual((GK, unit_of(GK)), ((0x200 << 32) | EM, EM))
        pick = self.decide(_snap({EM: 0}, seq=10), _snap({EM: 0x84}, seq=11))
        self.assertEqual([(d.hash, d.ap_location_id, d.action) for d in pick.decisions], [(EM, 990010, AUTO_SEND)])
        gift = self.decide(_snap({EM: 0x80}, seq=12), _snap({EM: 0x280}, seq=13), accepted=frozenset({EM}))
        self.assertEqual([(d.hash, d.ap_location_id, d.action) for d in gift.decisions], [(GK, 990011, AUTO_SEND)])
        self.assertEqual((gift.changed_unit_count, gift.flip_count, gift.discontinuity), (1, 1, False))
        seen = self.decide(_snap({EM: 0x84}, seq=14), _snap({EM: 0x80}, seq=15), accepted=frozenset({EM}))
        self.assertEqual((seen.decisions, seen.discontinuity), ((), False))   # NEW marker 0x04 cleared: nothing
        both = self.decide(_snap({EM: 0}, seq=16), _snap({EM: 0x280}, seq=17))
        self.assertEqual(sorted((d.hash, d.action) for d in both.decisions), [(EM, AUTO_SEND), (GK, AUTO_SEND)])

    def test_event_keys_baseline_and_journal(self):
        self.assertEqual(json.loads(event_key_for(SCOPE, EM)), {"domain": EVENT_DOMAIN_TAG, "scope": SCOPE, "hash": EM})
        self.assertEqual(json.loads(event_key_for(SCOPE, GK)),
                         {"domain": EVENT_DOMAIN_TAG, "scope": SCOPE, "hash": EM, "mask": GIFT_MASK})
        rec = capture_baseline(_snap({EM: 0x80}, seq=10), _snap({EM: 0x80}, seq=11), EM_MASKS, EM_BINDINGS, SCOPE)
        self.assertEqual(rec["set_hashes"], [EM])
        rec = capture_baseline(_snap({EM: 0x280}, seq=10), _snap({EM: 0x280}, seq=11), EM_MASKS, EM_BINDINGS, SCOPE)
        self.assertEqual(rec["set_hashes"], [EM, GK])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "b.json")
            write_baseline(path, rec)
            self.assertEqual(load_baseline(path, scope=SCOPE), frozenset({EM, GK}))
            journal = Journal(os.path.join(d, "j.sqlite3"))
            try:
                for seq, bits in ((21, 0x80), (23, 0x280)):
                    step = self.decide(_snap({EM: bits & 0x80 if seq == 23 else 0}, seq=seq - 1), _snap({EM: bits}, seq=seq),
                                       accepted=known_sets(journal, SCOPE, EM_BINDINGS, EM_MASKS)[0])
                    self.assertEqual(apply_step(journal, SCOPE, step, EM_BINDINGS, EM_MASKS, boot_id="boot-1",
                                                sequence=seq)["auto_new"], 1)
                self.assertEqual(journal.check_state(990010), CheckState.PENDING)
                self.assertEqual(journal.check_state(990011), CheckState.PENDING)
                self.assertEqual(known_sets(journal, SCOPE, EM_BINDINGS, EM_MASKS), (frozenset({EM, GK}), frozenset()))
            finally:
                journal.close()

    def test_mapping_extra_bindings_and_rejections(self):
        def mapping(extra, mask=0x80, flags=()):
            return {"schema": "pragmata.state_units_watch/1", "units": [
                {"hash": EM, "mask": mask, "ap_location_id": None, "flags": list(flags), "extra_bindings": extra}]}
        masks, bindings = load_watch_mapping(mapping([{"mask": GIFT_MASK, "ap_location_id": 990011}]))
        self.assertEqual((masks, bindings), ({EM: 0x80, GK: GIFT_MASK}, {GK: 990011}))
        for bad in (mapping([{"mask": 0x80, "ap_location_id": 1}]),                   # the unit's own mask
                    mapping([{"mask": 0x40, "ap_location_id": 1}]),                   # not an extra mask
                    mapping([{"mask": 0xFFFFFFFF, "ap_location_id": 1}]),
                    mapping([{"mask": GIFT_MASK, "ap_location_id": 1}] * 2),
                    mapping([{"mask": GIFT_MASK, "ap_location_id": 0}]),
                    mapping([{"mask": GIFT_MASK, "ap_location_id": 1}], flags=[SHARED_HASH_FLAG]),
                    mapping({"mask": GIFT_MASK})):
            with self.subTest(bad=str(bad)[-90:]):
                with self.assertRaises(StateUnitsError):
                    load_watch_mapping(bad)
        with self.assertRaises(ValueError):   # a key that does not encode its mask
            validate_bindings({GK: 1}, {EM: 0x80, GK: 0x80})


class TestBaseline(unittest.TestCase):
    def test_capture_write_load(self):
        prev, cur = _snap({W: 0x80, K: 0x80}, seq=10), _snap({W: 0x80, K: 0x80, L: 0x21}, seq=11)
        record = capture_baseline(prev, cur, MASKS, BINDINGS, SCOPE)
        self.assertEqual((record["schema"], record["set_hashes"]), (BASELINE_SCHEMA, [W, K]))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "baseline.json")
            write_baseline(path, record)
            with self.assertRaises(FileExistsError):
                write_baseline(path, record)
            baseline = load_baseline(path, scope=SCOPE)
            self.assertEqual(baseline, frozenset({W, K}))
            with self.assertRaises(BaselineError):
                load_baseline(path, scope="other-scope")
        # Baselined hashes never decide; the flip inside the bind pair (L) still does.
        step = _decide(cur, _snap({W: 0x80, K: 0x80, L: 0x21}, seq=12), baseline=baseline)
        self.assertEqual(_only(step), (PARK, "no_observed_transition"))
        self.assertEqual(step.decisions[0].hash, L)

    def test_capture_requires_qualified_pair(self):
        with self.assertRaises(BaselineError):
            capture_baseline(_snap(seq=10, gm=LOADING_MODE), _snap(seq=11), MASKS, BINDINGS, SCOPE)
        with self.assertRaises(BaselineError):
            capture_baseline(_snap(seq=10, known=False), _snap(seq=11), MASKS, BINDINGS, SCOPE)
        with self.assertRaises(BaselineError):   # re-emitted (stale) block
            capture_baseline(_snap(seq=10), _snap(seq=11, read_sequence=10), MASKS, BINDINGS, SCOPE)
        with self.assertRaises(BaselineError):   # a bound hash missing from a block
            capture_baseline(_snap(seq=10), _snap(seq=11, block=_block({W: 0}, read_sequence=11)),
                             MASKS, BINDINGS, SCOPE)


if __name__ == "__main__":
    unittest.main()
