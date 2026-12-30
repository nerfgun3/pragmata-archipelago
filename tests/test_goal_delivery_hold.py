"""After the goal fired no native delivery happens any more (--deliver-after-goal restores it). Receipts are
journaled normally; one summary feed line. Fakes only; not live evidence.

    .venv/Scripts/python.exe -I -m unittest discover -s tests -p test_goal_delivery_hold.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.journal import Identity, Journal  # noqa: E402
from bridge import AP_GAME  # noqa: E402
from live_runner.grant_config import GrantConfig  # noqa: E402
from live_runner.session import RunnerSession  # noqa: E402
from live_runner.session_store import delivery_states  # noqa: E402

SEED, SLOT = "seed-hold", "Slot"


class GoalDeliveryHold(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        (self.tmp / "ws").mkdir()
        self.clock = [100.0]
        self.sessions = []
        self.j = Journal(str(self.tmp / "j.sqlite"))
        self.j.bind_identity(Identity(schema_version=1, game=AP_GAME, seed=SEED, team=0, slot=SLOT,
                                      save_attestation="synthetic"))
        for i in range(3):
            self.j.record_receipt(i, 9900001, 1001 + i, 1, 0)

    def tearDown(self):
        for s in self.sessions:
            s.close()
        self.j.close()
        self._tmp.cleanup()

    def mk(self, **kw):
        cfg = GrantConfig(data_root=str(self.tmp / "ws"), nonce="rehs-test-0001", runner_id="mock-runner",
                               build_id="mock-build", run_label="fixture-run", operator_attestation="synthetic",
                               operator_authorization_ref="fixture only", exe_sha256="e", loader_sha256="l",
                               code_pointer_hex="c")
        rd = self.tmp / ("run%d" % len(self.sessions))
        rd.mkdir()
        self.rd = rd
        s = RunnerSession(journal=self.j, catalog=None, table=None, masks={}, state_unit_bindings={}, seed=SEED,
                           slot_name=SLOT, run_dir=rd, state_dir=rd, grants="proven",
                           grant_cfg=cfg, journal_path=str(self.tmp / "j.sqlite"), clock=lambda: self.clock[0],
                           weapon_settle_seconds=0, weapon_ui_quiet_seconds=0, boot_gate=False, notify="on", **kw)
        from bridge.grant_descriptors import grant_descriptor_for_item
        s.descriptor_for_receipt = lambda r: grant_descriptor_for_item(r.item_id)
        s.sent = []
        s._deliver_job = lambda idx: (s.sent.append(idx) or ({}, [], None))
        s._goal_enabled = True
        self.sessions.append(s)
        return s

    def feed_lines(self):
        from bridge import ap_notify
        root = str(self.tmp / "ws")
        n = ap_notify.highest_seq(root)
        return n

    def events(self):
        p = self.rd / "run_log.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def drain(self, s):
        for f in list(s._futs):
            f.result(timeout=10)
        s.drain_grants()

    def test_before_goal_delivers(self):
        s = self.mk()
        s.process_receipts()
        self.drain(s)
        self.assertEqual(sorted(s.sent), [0, 1, 2])

    def test_each_source_disables_and_journals(self):
        for source in ("chapter_flag", "campaign_clear", "chapter", "campaign_clear_final_boss"):
            with self.subTest(source=source):
                s = self.mk()
                snap = type("S", (), {"sequence": 5})()
                s._fire_goal(source, snap)
                self.assertTrue(s._goal_sent)
                s.process_receipts()
                s.process_receipts()
                self.drain(s)
                self.assertEqual(s.sent, [])
                self.assertEqual(s._handled, set())                  # nothing handled / failed / ambiguous
                self.assertTrue(all(delivery_states(self.j, i) == [] for i in range(3)))
                self.assertEqual(len(list(self.j.iter_receipts())), 3)
                ev = [e for e in self.events() if e.get("event") == "grants_disabled_after_goal"]
                self.assertEqual(len(ev), 1)
                self.assertEqual(ev[0]["source"], source)
                self.assertEqual(s._early_toasted, set())            # no per-receipt toast

    def test_in_flight_grant_unaffected_and_one_summary_line(self):
        s = self.mk()
        s.process_receipts()                                         # queued before the goal
        s._fire_goal("chapter_flag", type("S", (), {"sequence": 1})())
        self.drain(s)
        self.assertEqual(sorted(s.sent), [0, 1, 2])
        s2 = self.mk()
        s2._goal_sent = True
        before = self.feed_lines()
        s2.process_receipts()
        s2.process_receipts()                                        # same count: no rewrite
        self.assertEqual(self.feed_lines(), before + 1)
        self.assertEqual(s2.counters["notify_goal_summary_written"], 1)

    def test_resumed_runner_with_goal_sent_and_boot_change_stay_disabled(self):
        s = self.mk()
        s._goal_sent = True                                          # as loaded from goal_state.json
        s._gb_boot = "boot-A"
        s.process_receipts()
        s._gb_boot = "boot-B"                                        # new boot: still disabled
        s.process_receipts()
        self.drain(s)
        self.assertEqual(s.sent, [])
        ev = [e for e in self.events() if e.get("event") == "grants_disabled_after_goal"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["source"], "goal_state_resumed")

    def test_deliver_after_goal_restores_delivery(self):
        s = self.mk(deliver_after_goal=True)
        s._goal_sent = True
        s.process_receipts()
        self.drain(s)
        self.assertEqual(sorted(s.sent), [0, 1, 2])
        self.assertEqual([e for e in self.events() if e.get("event") == "grants_disabled_after_goal"], [])


if __name__ == "__main__":
    unittest.main()
