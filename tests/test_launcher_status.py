import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from launcher import status as S  # noqa: E402

CATALOG = REPO / "worlds" / "pragmata" / "catalog.json"


def jl(*evs):
    return "".join(json.dumps(e) + "\n" for e in evs)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()
        self.root = Path(self.tmp.name) / "data"
        (self.root / "pragmata_ap" / "notify").mkdir(parents=True)
        self.now = [1000.0]
        self.agg = S.StatusAggregator(self.run_dir, self.root, CATALOG, clock=lambda: self.now[0],
                                      observer_every=5.0)

    def log(self, *evs):
        with open(self.run_dir / "run_log.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(jl(*evs))

    def status(self, **kw):
        p = self.run_dir / "status.json"
        p.write_text(json.dumps(kw), encoding="utf-8")
        os.utime(p, (self.now[0], self.now[0]))

    def notify(self, seq, item, sender="Bob", kind="received", ts="2026-12-16T10:00:00Z", **kw):
        d = {"schema": "pragmata.ap_notify/1", "seq": seq, "item": item, "sender": sender,
             "classification": "filler", "kind": kind, "ts": ts}
        d.update(kw)
        (self.root / "pragmata_ap" / "notify" / ("%08d.json" % seq)).write_text(json.dumps(d), encoding="ascii")

    def observer(self, doc, mtime=None):
        p = self.root / "pragmata_ap" / "observer.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        if mtime:
            os.utime(p, (mtime, mtime))

    def snap(self):
        self.agg.update()
        return self.agg.snapshot()

    def codes(self, s):
        return {a["code"]: a for a in s["attention"]}


class TailTests(Base):
    def test_missing_then_partial_then_append(self):
        t = S.RunLogTail(self.run_dir / "run_log.jsonl")
        self.assertEqual(t.read_new(), [])
        p = self.run_dir / "run_log.jsonl"
        p.write_bytes(b'{"event":"start"}\n{"event":"con')
        self.assertEqual([e["event"] for e in t.read_new()], ["start"])
        with open(p, "ab") as f:
            f.write(b'nected"}\nnot json\n\xff\xfe\n{"event":"x"}\n')
        self.assertEqual([e["event"] for e in t.read_new()], ["connected", "x"])
        self.assertEqual(t.bad_lines, 2)
        self.assertEqual(t.read_new(), [])

    def test_truncation_restarts(self):
        p = self.run_dir / "run_log.jsonl"
        t = S.RunLogTail(p)
        p.write_text(jl({"event": "a"}, {"event": "b"}))
        t.read_new()
        p.write_text(jl({"event": "c"}))
        self.assertEqual([e["event"] for e in t.read_new()], ["c"])


class SnapshotTests(Base):
    def test_everything_missing(self):
        s = self.snap()
        self.assertEqual(set(s), {"runner", "connection", "checks", "items", "attention", "gates", "goal",
                                  "feed", "tutorial", "bad_log_lines"})
        self.assertFalse(s["connection"]["connected"])
        self.assertEqual(s["attention"], [])
        self.assertEqual(s["feed"], [])
        json.dumps(s)

    def test_connected_derived_and_status(self):
        self.log({"event": "start", "t": 990}, {"event": "connected", "t": 991})
        self.assertTrue(self.snap()["connection"]["connected"])
        self.log({"event": "connection_lost", "t": 995}, {"event": "reconnect_attempt", "ok": False, "t": 996})
        s = self.snap()
        self.assertFalse(s["connection"]["connected"])
        self.assertEqual(s["connection"]["reconnect_failures"], 1)
        self.log({"event": "reconnected", "t": 997})
        s = self.snap()
        self.assertTrue(s["connection"]["connected"])
        self.assertEqual(s["connection"]["reconnects"], 1)
        self.status(connected=False, last_event_t=998.5)
        s = self.snap()
        self.assertFalse(s["connection"]["connected"])      # status field wins
        self.assertEqual(s["connection"]["last_event_t"], 998.5)

    def test_stopped_and_stale(self):
        self.log({"event": "start", "t": 990})
        self.status(sent_distinct=3, confirmed=2, pending=1)
        self.now[0] += 30
        s = self.snap()
        self.assertFalse(s["runner"]["stale"])               # first stale poll does not count yet
        self.now[0] += 6
        s = self.snap()
        self.assertTrue(s["runner"]["stale"])
        self.assertIn("runner_stale", self.codes(s))
        self.assertEqual(s["checks"], {"sent_distinct": 3, "confirmed": 2, "pending": 1})
        self.log({"event": "stop", "stopped": "interrupt", "t": 1031})
        s = self.snap()
        self.assertFalse(s["runner"]["stale"])
        self.assertEqual(s["runner"]["stopped"], "interrupt")

    def test_stopped_from_summary(self):
        (self.run_dir / "summary.json").write_text(json.dumps({"stopped": "end"}))
        self.assertEqual(self.snap()["runner"]["stopped"], "end")

    def test_attention_codes(self):
        self.log({"event": "start", "t": 990},
                 {"event": "grants_stopped", "reason": "ambiguous_delivery_needs_operator", "t": 991},
                 {"event": "wrong_save_suspected", "reasons": ["hash"], "t": 992},
                 {"event": "save_fingerprint", "verdict": "block", "reasons": ["x"], "t": 993},
                 {"event": "reconnect_budget_exhausted", "t": 994},
                 {"event": "grant_pending_unproven", "receipt": 4, "t": 995})
        a = self.codes(self.snap())
        for c in ("grants_stopped", "wrong_save_suspected", "save_fingerprint", "reconnect_budget_exhausted",
                  "grant_pending_unproven"):
            self.assertIn(c, a)
        g = a["grants_stopped"]
        self.assertEqual(g["level"], "error")
        self.assertIn("never auto-resolved", g["text"])
        self.assertIn("review", g["text"])
        self.assertIn("tools/resolve_delivery.py", g["action"])
        self.assertIn("dry-run", g["action"])
        self.assertIn("tools/session_inspect.py journal", g["action"])

    def test_fingerprint_accepted_no_attention(self):
        self.log({"event": "save_fingerprint", "verdict": "accepted", "t": 1})
        self.assertNotIn("save_fingerprint", self.codes(self.snap()))

    def test_observer_stale(self):
        self.log({"event": "start", "t": 990})
        self.observer({}, mtime=self.now[0] - 100)          # leftover of an earlier session: never flagged
        self.assertNotIn("observer_stale", self.codes(self.snap()))
        self.observer({}, mtime=self.now[0] + 1)            # the game wrote it during this session ...
        self.now[0] += 10
        self.assertNotIn("observer_stale", self.codes(self.snap()))
        self.now[0] += 60                                   # ... and then stopped writing
        self.assertIn("observer_stale", self.codes(self.snap()))

    def test_player_mode_hides_dev_warnings_and_rewords(self):
        P = S.attention_items
        st = {"grants_stopped": "ambiguous_delivery_needs_operator", "wrong_save_suspected": True}
        ev = {"save_fingerprint": {"verdict": "block", "reasons": "x"}, "pending_unproven": 2,
              "wrong_save_reasons": "older:cleared 9->6"}
        out = {a["code"]: a for a in P(st, ev, {"stale": True}, True, player=True)}
        self.assertEqual(set(out), {"grants_stopped", "wrong_save_suspected", "grant_pending_unproven"})
        blob = " ".join(a["text"] + " " + a["action"] for a in out.values())
        for bad in ("tools/", "session_inspect", "resolve_delivery", "older:", "observer", "run log"):
            self.assertNotIn(bad, blob)
        dev = {a["code"] for a in P(st, ev, {"stale": True}, True)}
        self.assertTrue({"observer_stale", "runner_stale", "save_fingerprint"} <= dev)
        o2 = {a["code"]: a for a in P({"grants_stopped": "other_code"}, {}, {}, False, player=True)}
        self.assertNotIn("other_code", o2["grants_stopped"]["text"])

    def test_new_game_bind_note_waits_60s(self):
        self.log({"event": "start", "t": 990})
        self.status(save_guard="pending_new_game_bind:manual_save_seen")
        self.assertNotIn("new_game_bind", self.codes(self.snap()))
        self.now[0] += 61
        self.status(save_guard="pending_new_game_bind:manual_save_seen")
        self.assertIn("new_game_bind", self.codes(self.snap()))
        self.status(save_guard="bound")
        self.assertNotIn("new_game_bind", self.codes(self.snap()))

    def test_player_hung_runner_card_after_90s(self):
        self.agg.player = True
        self.log({"event": "start", "t": 990})
        self.status(connected=True)
        self.now[0] += 30
        self.snap(); self.now[0] += 6
        self.assertNotIn("runner_hung", self.codes(self.snap()))      # stale, but not long enough
        self.now[0] += 70
        a = self.codes(self.snap())
        self.assertIn("runner_hung", a)
        self.assertNotIn("runner_stale", a)
        self.assertIn("items are kept", a["runner_hung"]["action"])
        self.agg.player = False                                        # dev: unchanged (runner_stale, no hung card)
        a = self.codes(self.snap())
        self.assertIn("runner_stale", a)
        self.assertNotIn("runner_hung", a)

    def test_aggregator_player_flag_hides_stale(self):
        self.agg.player = True
        self.log({"event": "start", "t": 990})
        self.observer({}, mtime=self.now[0] + 1)
        self.now[0] += 100
        self.snap()
        self.now[0] += 10
        self.assertEqual(self.codes(self.snap()), {})

    def test_counters_and_goal(self):
        self.log({"event": "start", "t": 1}, {"event": "grant", "clean": True, "t": 2},
                 {"event": "grant", "clean": False, "t": 3}, {"event": "goal_triggered", "t": 4})
        s = self.snap()
        self.assertEqual((s["items"]["grant_clean"], s["items"]["grant_not_clean"]), (1, 1))
        self.assertTrue(s["goal"]["goal_triggered"])
        self.assertFalse(s["goal"]["goal_sent"])
        self.status(goal_sent=1, receipts_journalled=5)
        s = self.snap()
        self.assertTrue(s["goal"]["goal_sent"])
        self.assertEqual(s["items"]["receipts_journalled"], 5)


class FeedGateTests(Base):
    def test_feed_wording_and_cap(self):
        self.notify(1, "Pure Lunum", sender="Alice", location="Box 1")
        self.notify(2, "Sword", sender="Me", sender_is_self=True)
        self.notify(3, "Sent Bow to Carol (Chest)", sender="Archipelago", kind="message")
        s = self.snap()
        self.assertEqual([f["text"] for f in s["feed"]],
                         ["Received Pure Lunum from Alice (Box 1)", "Found your Sword",
                          "Sent Bow to Carol (Chest)"])
        self.assertEqual([f["kind"] for f in s["feed"]], ["received", "found", "sent"])
        self.assertEqual(s["items"]["recent"][0]["name"], "Pure Lunum")

    def test_feed_cap_and_order(self):
        for i in range(1, 131):
            self.notify(i, "Item %d" % i)
        s = self.snap()
        self.assertEqual(len(s["feed"]), 100)
        self.assertEqual(s["feed"][0]["seq"], 31)
        self.assertEqual(s["feed"][-1]["seq"], 130)
        self.assertEqual(len(s["items"]["recent"]), 20)
        self.notify(131, "More")
        s = self.snap()
        self.assertEqual(s["feed"][-1]["text"], "Received More from Bob")
        self.assertEqual(len(s["feed"]), 100)

    def test_old_run_toasts_skipped(self):
        self.log({"event": "start", "t": 1797415200.0})       # 2026-12-16T10:00:00Z
        self.notify(1, "Old", ts="2026-12-15T10:00:00Z")
        self.notify(2, "New", ts="2026-12-16T10:00:05Z")
        self.assertEqual([f["seq"] for f in self.snap()["feed"]], [2])

    def test_gates(self):
        t0 = 1797415205.0
        self.log({"event": "start", "t": t0 - 5})
        self.notify(1, "Ability: Lim Eraser", ts="2026-12-16T10:00:05Z")
        self.notify(2, "Ability: Cleanse - arriving shortly", ts="2026-12-16T10:00:06Z")
        self.log({"event": "grant", "clean": True, "t": t0 + 1})
        self.observer({"overdrive_block": {"perks": {"lim_eraser": {"blocked": 0}, "cleanse": {"blocked": 7},
                                                     "overdrive": {"blocked": 2}}},
                       "enhance_levels": {"perks": [{"perk_id": 4251594225, "level": 1, "unlocked": True}]}})
        g = self.snap()["gates"]
        self.assertEqual(g["lim_eraser"], {"received": True, "delivered": True, "blocked_count": 0, "owned": False})
        self.assertTrue(g["cleanse"]["received"])
        self.assertEqual(g["cleanse"]["blocked_count"], 7)
        self.assertTrue(g["cleanse"]["owned"])
        self.assertTrue(g["cleanse"]["delivered"])
        self.assertEqual(g["deletion_protocol"], {"received": False, "delivered": False, "blocked_count": 0,
                                                  "owned": False})
        self.assertEqual(g["overdrive"]["blocked_count"], 2)

    def test_gate_not_delivered_without_clean_grant(self):
        self.notify(1, "Ability: Lim Eraser")
        g = self.snap()["gates"]["lim_eraser"]
        self.assertTrue(g["received"])
        self.assertFalse(g["delivered"])
        self.assertIsNone(g["owned"])


class ObserverTests(Base):
    def test_parse_only_on_change(self):
        self.observer({"a": 1})
        self.snap()
        self.assertEqual(self.agg.obs_parses, 1)
        self.now[0] += 10
        self.snap()
        self.assertEqual(self.agg.obs_parses, 1)
        self.now[0] += 10
        self.observer({"a": 2, "b": "longer"})
        self.snap()
        self.assertEqual(self.agg.obs_parses, 2)

    def test_throttled_by_observer_every(self):
        self.observer({"a": 1})
        self.snap()
        self.observer({"a": 2, "padding": "x" * 50})
        self.now[0] += 1
        self.snap()
        self.assertEqual(self.agg.obs_parses, 1)
        self.now[0] += 5
        self.snap()
        self.assertEqual(self.agg.obs_parses, 2)

    def test_partial_observer_tolerated(self):
        (self.root / "pragmata_ap" / "observer.json").write_text('{"a": ')
        self.snap()
        self.assertEqual(self.agg.obs_parses, 0)

    def test_big_observer(self):
        doc = {"junk": [{"k": "x" * 40, "v": i, "w": [i, i + 1]} for i in range(50000)],
               "overdrive_block": {"perks": {"cleanse": {"blocked": 3}}}}
        self.observer(doc)
        self.assertGreater((self.root / "pragmata_ap" / "observer.json").stat().st_size, 4_000_000)
        t = time.time()
        s = self.snap()
        self.assertLess(time.time() - t, 5.0)
        self.assertEqual(s["gates"]["cleanse"]["blocked_count"], 3)


if __name__ == "__main__":
    unittest.main()
