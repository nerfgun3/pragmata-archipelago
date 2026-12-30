"""Wiring of red_gate_sync + filament_assist in the entry and the launcher bundle, and the
dev-only profile flag mechanism (Profile.dev_opt_flags -> build_bundle opt_flags). Offline, no game."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from launcher import install as I  # noqa: E402
from launcher import profiles as P  # noqa: E402

ENTRY = (REPO / "lua/autorun/pragmata_ap.lua").read_bytes()
NEW_FLAGS = ("RED_GATE_SYNC_ENABLED", "FILAMENT_ASSIST_ENABLED")
DEV = ()      # no active dev-only entry flag is left
# dev flags whose code is gone: still accepted so old profiles validate, but no line in the entry
RETIRED = ("FILAMENT_ASSIST_DEV_FORCE", "FILAMENT_ASSIST_DEV_T1", "FILAMENT_ASSIST_LOG_ONLY", "RED_GATE_SYNC_LOG_ONLY",
           "WEAPON_DROP_NATIVE_LOG_ONLY", "STAMP_SHOP_ICON_SURVEY", "STAMP_SHOP_LOG_ONLY", "STAMP_SHOP_ICON_LOG_ONLY")
# now part of FLAGS, still accepted as a no-op dev flag
GRADUATED = ("NODE_SIM_VANILLA_ENABLED", "STAMP_SHOP_ICON_ENABLED")


def bundle(tmp, opt_flags=()):
    return I.build_bundle(REPO, tmp / "game", tmp / "out", installed_hashes={I.ENTRY_REL: "x" * 64},
                          baseline_sha="x" * 64, baseline="dev", tag="-- [T]", ts="20260101T000000Z", opt_flags=opt_flags)


class Wiring(unittest.TestCase):
    def test_flags_and_newmods(self):
        for f in NEW_FLAGS:
            self.assertIn(f, I.FLAGS)
        for f in DEV:
            self.assertNotIn(f, I.FLAGS)
        self.assertIn("red_gate_sync.lua", I.NEWMODS)
        self.assertIn("filament_assist.lua", I.NEWMODS)
        self.assertEqual(I.DEV_OPT_FLAGS, DEV + GRADUATED + RETIRED)
        self.assertEqual(I.GRADUATED_DEV_OPT_FLAGS, GRADUATED)
        self.assertEqual(I.RETIRED_DEV_OPT_FLAGS, RETIRED)
        for f in RETIRED:
            self.assertNotIn(f, I.FLAGS)
        for f in GRADUATED:
            self.assertIn(f, I.FLAGS)

    def test_every_flag_is_exactly_one_false_line(self):
        for f in NEW_FLAGS + DEV + GRADUATED:
            self.assertEqual(len(re.findall(rb"^local " + f.encode() + rb" = false\r?$", ENTRY, re.M)), 1, f)
        for f in RETIRED:
            self.assertNotIn(f.encode(), ENTRY, f)

    def test_entry_calls_are_pcalled_and_snapshot_blocks_set(self):
        s = ENTRY.decode()
        for mod in ("red_gate_sync", "filament_assist"):
            self.assertIn("pcall(%s.poll, snap)" % mod, s)
            self.assertIn("pcall(%s.try_install" % mod, s)
            self.assertIn("snap.%s = " % mod, s)
        self.assertRegex(s, r"if FILAMENT_ASSIST_ENABLED then\s+observer\.set_game_mode_enabled\(true\)\s+"
                            r"observer\.set_chapter_state_enabled\(true\)")
        self.assertRegex(s, r"if RED_GATE_SYNC_ENABLED then\s+observer\.set_game_mode_enabled\(true\)\s+"
                            r"observer\.set_campaign_state_enabled\(true\)")

    def test_default_bundle_flips_only_flags(self):
        with tempfile.TemporaryDirectory() as t:
            b = bundle(Path(t))
            entry = b.read(I.ENTRY_REL)
            for f in NEW_FLAGS + GRADUATED:
                self.assertIn(b"local " + f.encode() + b" = true", entry)
            for f in DEV:
                self.assertIn(b"local " + f.encode() + b" = false", entry)
            self.assertEqual(b.meta["options"]["opt_flags"], [])
            self.assertIn("pragmata_ap/red_gate_sync.lua", "".join(b.files))

    def test_retired_dev_flags_are_accepted_no_ops(self):
        # their code is gone: a profile that still lists one validates and builds exactly the default entry
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            kw = dict(installed_hashes={I.ENTRY_REL: "x" * 64}, baseline_sha="x" * 64, baseline="dev", tag="-- [T]",
                      ts="20260101T000000Z")
            b0 = I.build_bundle(REPO, base / "game", base / "o0", **kw)
            for n, flag in enumerate(RETIRED):
                self.assertEqual(I.check_dev_opt_flags([flag]), (flag,))
                b1 = I.build_bundle(REPO, base / "game", base / ("o%d" % (n + 1)), opt_flags=(flag,), **kw)
                self.assertEqual(b0.read(I.ENTRY_REL), b1.read(I.ENTRY_REL), flag)
                self.assertEqual(b1.meta["options"]["opt_flags"], [flag])

    def test_graduated_flags_ship_on_and_their_old_dev_flag_is_a_no_op(self):
        # NODE_SIM_VANILLA_ENABLED, STAMP_SHOP_ICON_ENABLED: shipped (bundle FLAGS); a profile
        # that still lists the old dev flag validates and builds the same entry (the flag line is already true), and
        # the record keeps the profile's flag list (supervisor comparison)
        for flag in GRADUATED:
            self.assertIn(flag, I.FLAGS)
            self.assertIn(flag, I.DEV_OPT_FLAGS)
            self.assertEqual(I.check_dev_opt_flags([flag]), (flag,))
            with tempfile.TemporaryDirectory() as t:
                base = Path(t)
                kw = dict(installed_hashes={I.ENTRY_REL: "x" * 64}, baseline_sha="x" * 64, baseline="dev", tag="-- [T]",
                          ts="20260101T000000Z")
                b0 = I.build_bundle(REPO, base / "game", base / "o0", **kw)
                b1 = I.build_bundle(REPO, base / "game", base / "o1", opt_flags=(flag,), **kw)
                self.assertEqual(b0.read(I.ENTRY_REL), b1.read(I.ENTRY_REL), flag)
                self.assertIn(b"local " + flag.encode() + b" = true  -- [T]", b0.read(I.ENTRY_REL))
                self.assertEqual(b1.meta["options"]["opt_flags"], [flag])
                P.save_profile(t, P.Profile(id="p", label="P", slot="S", seed_name="s", host="localhost", port=38281,
                                            dev_opt_flags=[flag]))
                self.assertEqual(P.load_profile(t, "p").dev_opt_flags, [flag])

    def test_non_allowlisted_dev_flag_refused(self):
        with tempfile.TemporaryDirectory() as t:
            for bad in ("WEAPON_STATE_GUARD_ENABLED", "RED_GATE_SYNC_ENABLED", "NOPE"):
                with self.assertRaises(I.BundleError):
                    bundle(Path(t), opt_flags=(bad,))
        with self.assertRaises(I.BundleError):
            I.check_dev_opt_flags("FILAMENT_ASSIST_DEV_T1")


class ProfileDev(unittest.TestCase):
    def make(self, **kw):
        base = dict(id="p", label="P", slot="S", seed_name="seed1", host="localhost", port=38281)
        base.update(kw)
        return P.Profile(**base)

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as t:
            P.save_profile(t, self.make(dev_opt_flags=["FILAMENT_ASSIST_DEV_T1", "RED_GATE_SYNC_LOG_ONLY"]))
            self.assertEqual(P.load_profile(t, "p").dev_opt_flags, ["FILAMENT_ASSIST_DEV_T1", "RED_GATE_SYNC_LOG_ONLY"])
            self.assertEqual(self.make().dev_opt_flags, [])

    def test_old_profile_without_field_loads(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "profiles" / "old"
            d.mkdir(parents=True)
            old = self.make(id="old").to_dict()
            del old["dev_opt_flags"]
            (d / "profile.json").write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(P.load_profile(t, "old").dev_opt_flags, [])

    def test_bad_dev_flag_refused(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(P.ProfileError):
                P.save_profile(t, self.make(dev_opt_flags=["WEAPON_STATE_GUARD_ENABLED"]))
            with self.assertRaises(P.ProfileError):
                P.save_profile(t, self.make(dev_opt_flags="FILAMENT_ASSIST_DEV_T1"))


if __name__ == "__main__":
    unittest.main()
