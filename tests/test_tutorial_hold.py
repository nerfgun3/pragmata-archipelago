"""Tutorial hold + new-game save binding of the runner (decisions only; fakes, no live evidence).

    .venv/Scripts/python.exe -I -m unittest discover -s tests -p test_tutorial_hold.py
"""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

from live_runner.constants import TUTORIAL_CHAPTER_HASH, TUTORIAL_RELEASE_MARKER  # noqa: E402
from tests.support.patch_runner import patch_grant_kind_of  # noqa: E402
from bridge.journal import SUPPORTED_DELIVERY_ITEM_ID as ITEM  # noqa: E402
from bridge.native_session_grant import SHELTER_SCENES  # noqa: E402
from tests.test_chapter_state import _block as ch_block, _ctx  # noqa: E402
import tests.test_save_robustness as tsr  # noqa: E402

save_block, _journal = tsr._block, tsr._journal

SHELTER = next(iter(SHELTER_SCENES))
M010 = TUTORIAL_CHAPTER_HASH


def _raw(seq, *, scene=(1234,), m010_cleared=None, loads=(), boot="B1"):
    raw = {"scene": {"current_hashes": list(scene)}}
    ctxs = [_ctx(555, 1, "0")]
    if m010_cleared is not None:
        ctxs.append(_ctx(M010, 1, "1", cleared=m010_cleared))
    raw["chapter_state"] = ch_block(ctxs, seq=seq)
    raw.update(save_block(boot, loads=loads))
    raw["campaign_state"] = {"known": True, "fields": {"campaign_hash": 7, "playthrough_count": 0, "total_clear_count": 0}}
    return raw


class TutorialHold(unittest.TestCase):
    _session = tsr.RunnerSaveRobustness._session

    def _snap(self, boot="B1", seq=1):
        return types.SimpleNamespace(boot_id=boot, sequence=seq, inventory_known=True, known_quantities=lambda: {})

    def _mk(self, tmp, hold=True, guard=True):
        j = _journal(tmp)
        j.record_receipt(0, ITEM, 1000, 1, 0)
        sess = self._session(tmp, j, tutorial_hold=hold, save_guard=guard)
        sess._wg_ready_since = 0.0
        return j, sess

    def _obs(self, sess, raw, seq=1):
        sess._in_shelter = any(h in SHELTER_SCENES for h in raw["scene"]["current_hashes"])
        sess._observe_tutorial(raw, self._snap(seq=seq))

    def test_hold_queues_then_delivers_after_signal(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp, guard=False)
            self._obs(sess, _raw(1))                                   # intro: not cleared, not Shelter
            sess.process_receipts()
            self.assertEqual((sess.submitted, sess.counters["grant_tutorial_hold_deferred"]), ([], 1))
            self.assertNotIn(0, sess._handled)                         # still queued
            self.assertEqual(j.receipt_count(), 1)                     # journal unchanged
            self._obs(sess, _raw(2, m010_cleared=0))                   # present but not cleared
            sess.process_receipts()
            self.assertEqual(sess.submitted, [])
            self._obs(sess, _raw(3, m010_cleared=1), seq=3)
            self.assertTrue(sess._tutorial_done)
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0])
            j.close()

    def test_shelter_scene_signal_needs_ready_and_latches(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp, guard=False)
            sess._wg_ready_since = None                                # loading screen with the Shelter hash
            self._obs(sess, _raw(1, scene=(SHELTER,)))
            self.assertFalse(sess._tutorial_done)
            sess._wg_ready_since = 0.0
            self._obs(sess, _raw(2, scene=(SHELTER,)))
            self.assertTrue(sess._tutorial_done)
            self._obs(sess, _raw(3, scene=(1234,)))                    # leaving the Shelter: stays latched
            self.assertTrue(sess._tutorial_done)
            self.assertFalse(sess._tutorial_now)
            j.close()

    def test_stale_chapter_block_is_not_a_signal(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp, guard=False)
            raw = _raw(1, m010_cleared=1)
            self._obs(sess, raw, seq=2)                                # block read_sequence 1 != snapshot 2
            self.assertFalse(sess._tutorial_done)
            j.close()

    def test_latch_persists_across_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp, guard=False)
            self._obs(sess, _raw(1, m010_cleared=1), seq=1)
            self.assertEqual(j.get_meta("tutorial_done"), "1")
            sess2 = self._session(tmp, j, tutorial_hold=True)          # restart mid-run: no re-hold
            self.assertTrue(sess2._tutorial_done)
            self.assertIsNone(sess2._tutorial_hold_reason())
            j.close()

    def test_hold_off_is_noop(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp, hold=False, guard=False)
            self._obs(sess, _raw(1))
            self.assertFalse(sess._tutorial_done)
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0])
            self.assertEqual(sess.counters["grant_tutorial_hold_deferred"], 0)
            j.close()

    def test_dev_post_tutorial_start_unchanged(self):
        """The dev start save loads in the Shelter with chp_m010 cleared: signal true at once, a load exists, so the
        new-game bind is inactive and the normal load-bound guard decides exactly as before."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp)
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1, loads=[(1, 1.0, 4)])
            for _ in range(4):
                sess._observe_save(raw, self._snap())
                self._obs(sess, raw)
            self.assertTrue(sess._tutorial_done)
            self.assertEqual(j.save_fingerprint()["slot"], 4)          # bound by the LOAD, not as new game
            self.assertNotIn("new_game", j.save_fingerprint())
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0])
            j.close()

    def test_new_game_binds_without_load_only_after_tutorial(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp)
            raw = _raw(1)
            for _ in range(4):
                self._obs(sess, raw)
                sess._observe_save(raw, self._snap())
            sess.process_receipts()
            self.assertEqual(sess.submitted, [])                       # held by the tutorial
            self.assertIsNone(j.save_fingerprint())
            raw = _raw(2, scene=(SHELTER,), m010_cleared=1)
            self._obs(sess, raw, seq=2)
            sess._observe_save(raw, self._snap(seq=2))
            self.assertEqual(j.save_fingerprint()["new_game"], True)
            sess.process_receipts()
            self.assertEqual(sess.submitted, [0])
            j.close()

    def test_new_game_bind_never_overrides_or_skips_a_load(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            # (a) a load exists in the boot: only the normal guard may bind
            j, sess = self._mk(tmp)
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1, loads=[(1, 1.0, 2)])
            self._obs(sess, raw)
            sess._guard_pending = False
            self.assertFalse(sess._maybe_bind_new_game(raw, self._snap(), types.SimpleNamespace(
                healthy_for=lambda b: True, loads=(object(),), load_count=1)))
            self.assertIsNone(j.save_fingerprint())
            j.close()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # (b) a stored fingerprint is never replaced
            j, sess = self._mk(tmp)
            j.set_save_fingerprint({"slot": 3, "cleared": [1, 2], "cleared_count": 2}, boot_id="B0")
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1)
            self._obs(sess, raw)
            sess._observe_save(raw, self._snap())
            self.assertEqual(j.save_fingerprint()["slot"], 3)
            self.assertIsNone(sess._save_load_key)                     # still waits for a real load
            j.close()

    def test_new_game_fingerprint_still_blocks_older_save_load(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            self._obs(sess, _raw(0))                                   # the intro was observed first
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1)
            self._obs(sess, raw)
            sess._observe_save(raw, self._snap())
            self.assertIsNotNone(j.save_fingerprint())
            older = _raw(5, m010_cleared=0, loads=[(1, 1.0, 1)])        # a loaded save with less progress
            older["chapter_state"]["contexts"] = [c for c in older["chapter_state"]["contexts"] if c["chapter_hash"] != M010]
            for _ in range(4):
                sess._observe_save(older, self._snap(seq=5))
            self.assertIsNotNone(sess._wrong_save)
            self.assertIn("older", sess._wrong_save)
            j.close()

    # ---- review fixes: visibility, fallback releases, bind hardening -------------------------------
    def test_status_fields_and_release_toast(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch_grant_kind_of(lambda d: "k"):
            j, sess = self._mk(tmp, guard=False)
            toasts = []
            sess._notify = "on"
            sess._toast = toasts.append
            self.assertEqual(sess.tutorial_status(), ("waiting_for_intro_end", 0, "off"))
            self._obs(sess, _raw(1))
            sess.process_receipts()
            s = sess.summary()
            self.assertEqual((s["tutorial_hold"], s["tutorial_held_count"]), ("waiting_for_intro_end", 1))
            self._obs(sess, _raw(2, scene=(SHELTER,)), seq=2)
            self.assertEqual(sess.summary()["tutorial_hold"], "released")
            self.assertEqual(toasts, ["Intro finished: 1 held item is now delivered"])
            j.close()

    def test_hold_off_status(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp, hold=False, guard=True)
            self.assertEqual(sess.tutorial_status(), ("off", 0, "pending_load"))
            j.close()

    def test_marker_file_releases_once(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp, guard=False)
            marker = Path(tmp) / TUTORIAL_RELEASE_MARKER
            marker.write_text("x")
            sess._wg_ready_since = None                                # works without ready gameplay
            self._obs(sess, _raw(1))
            self.assertTrue(sess._tutorial_done)
            self.assertFalse(marker.exists())
            j.close()

    def test_load_and_manual_save_release_in_ready_gameplay_only(self):
        for kw, via in (({"loads": [(1, 1.0, 2)]}, "load"),):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                j, sess = self._mk(tmp)
                raw = _raw(1, **kw)
                sess._wg_ready_since = None
                sess._observe_save(raw, self._snap())
                self.assertFalse(sess._tutorial_done)
                sess._wg_ready_since = 0.0
                sess._observe_save(raw, self._snap())
                self.assertTrue(sess._tutorial_done)
                j.close()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            raw = _raw(1)
            raw.update(save_block("B1", saves=[(1, 1.0, 0)]))          # slot-0 autosave: never releases
            sess._observe_save(raw, self._snap())
            self.assertFalse(sess._tutorial_done)
            raw.update(save_block("B1", saves=[(2, 2.0, 3)]))          # manual slot 3
            sess._observe_save(raw, self._snap())
            self.assertTrue(sess._tutorial_done)
            j.close()

    def test_autosave_continue_load_keeps_hold_manual_load_releases(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            raw = _raw(1, loads=[(1, 1.0, 0)])                         # Continue = slot-0 autosave load in the intro
            for _ in range(5):
                self._obs(sess, raw)
                sess._observe_save(raw, self._snap())
            self.assertFalse(sess._tutorial_done)
            raw = _raw(2, loads=[(1, 1.0, 0), (2, 2.0, 3)])            # manual slot 3 load
            sess._observe_save(raw, self._snap())
            self.assertTrue(sess._tutorial_done)
            j.close()

    def test_script_reset_observer_after_real_load_never_binds_new_game(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            # counters lost: no loads, first ready poll finished
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1)
            for _ in range(4):
                self._obs(sess, raw)
                sess._observe_save(raw, self._snap())
            self.assertIsNone(j.save_fingerprint())
            self.assertEqual(sess.tutorial_status()[2], "pending_new_game_bind:intro_not_observed")
            j.close()

    def test_manual_save_before_signal_blocks_bind_and_unhealthy_is_surfaced(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            self._obs(sess, _raw(0))
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1)
            raw.update(save_block("B1", saves=[(1, 1.0, 2)]))
            self._obs(sess, raw)
            sess._observe_save(raw, self._snap())
            self.assertIsNone(j.save_fingerprint())
            self.assertEqual(sess.tutorial_status()[2], "pending_new_game_bind:manual_save_seen")
            j.close()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            j, sess = self._mk(tmp)
            self._obs(sess, _raw(0))
            raw = _raw(1, scene=(SHELTER,), m010_cleared=1)
            raw["save_observer"]["enabled"] = False                    # observer unhealthy
            self._obs(sess, raw)
            sess._observe_save(raw, self._snap())
            self.assertIsNone(j.save_fingerprint())
            self.assertEqual(sess.tutorial_status()[2], "pending_new_game_bind:observer_unhealthy")
            j.close()


if __name__ == "__main__":
    unittest.main()
