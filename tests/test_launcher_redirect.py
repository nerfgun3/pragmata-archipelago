"""Tests for launcher/redirect.py (save-path redirect, launcher side). Temp dirs only."""
import hashlib
import itertools
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from launcher import redirect as rd  # noqa: E402
from launcher import saves as saves_mod  # noqa: E402

LUA_RE = re.compile(r"^\./win64_ap_[A-Za-z0-9_-]{1,40}$")


def tree(d):
    return {p.relative_to(d).as_posix(): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(Path(d).rglob("*")) if p.is_file()}


class SeedTimestampTests(unittest.TestCase):
    def test_seed_keeps_original_mtimes(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "tpl"; src.mkdir(); root = Path(d) / "remote"; root.mkdir()
            for i, n in enumerate(("data00-1.bin", "data004Slot.bin")):
                (src / n).write_bytes(b"x" * (i + 1))
                os.utime(src / n, (1765000000 + i, 1765000000 + i))
            name = rd.ap_dir_name("p1")
            rd.ensure_ap_folder(root, name, src)
            for n in ("data00-1.bin", "data004Slot.bin"):
                self.assertEqual(int(os.stat(root / name / n).st_mtime), int(os.stat(src / n).st_mtime), n)


class NameTests(unittest.TestCase):
    def check(self, pid):
        name = rd.ap_dir_name(pid)
        self.assertTrue(LUA_RE.match("./" + name), (pid, name))
        self.assertTrue(rd.valid_dir_name(name))
        self.assertNotEqual(name, "win64_save")
        return name

    def test_simple_and_sanitised(self):
        # shape: 'win64_ap_' + 8 lowercase hex; long or hyphenated names fail in the game
        for pid in ("p1", "SEED-Hero_2", "a.b c/d", "82996579491657623075-PragmataV3"):
            name = rd.ap_dir_name(pid)
            self.assertRegex(name, r"^win64_ap_[0-9a-f]{8}$")
            self.assertEqual(name, "win64_ap_" + hashlib.sha256(pid.encode()).hexdigest()[:8])
        self.assertEqual(rd.ap_dir_name("p1"), rd.ap_dir_name("p1"))
        self.assertNotEqual(rd.ap_dir_name("p1"), rd.ap_dir_name("p2"))

    def test_matrix_matches_lua_regex(self):
        alphabet = ["a", "Z", "0", "_", "-", ".", " ", "/", "\\", "é", "中", "\n", "\x00", ":", "'"]
        n = 0
        for length in (0, 1, 2, 3):
            for combo in itertools.product(alphabet, repeat=length):
                self.check("".join(combo))
                n += 1
        for length in (39, 40, 41, 63, 64, 200):
            for ch in ("a", ".", "é", "-"):
                self.check(ch * length)
            self.check(("ab.-" * 100)[:length])
        self.assertGreater(n, 3000)

    def test_length_rules(self):
        for pid in ("a" * 40, "x" * 41, "y" * 500, ""):
            self.assertEqual(len(rd.ap_dir_name(pid)), 17)
        # distinct ids stay distinct
        self.assertNotEqual(rd.ap_dir_name("y" * 50 + "1"), rd.ap_dir_name("y" * 50 + "2"))
        self.assertNotEqual(rd.ap_dir_name("a.b" * 20), rd.ap_dir_name("a_b" * 20))  # same sanitised text, other hash

    def test_valid_dir_name(self):
        for bad in ("win64_save", "win64_ap_", "win64_ap_a b", "./win64_ap_a", "win64_ap_" + "a" * 41, None, 5):
            self.assertFalse(rd.valid_dir_name(bad), bad)


class FlagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.game = Path(self.tmp.name) / "game"
        self.game.mkdir()

    def test_write_read_remove(self):
        self.assertIsNone(rd.read_flag(self.game))
        nonce = rd.write_flag(self.game, "win64_ap_p1", now=1_800_000_000)
        p = rd.flag_path(self.game)
        self.assertEqual(p, self.game / "reframework/data/pragmata_ap/save_redirect.json")
        raw = p.read_bytes()
        raw.decode("ascii")
        d = json.loads(raw)
        self.assertEqual(sorted(d), ["created_utc", "dir", "nonce", "schema"])
        self.assertEqual(d["schema"], "pragmata.save_redirect/1")
        self.assertEqual(d["dir"], "./win64_ap_p1")
        self.assertTrue(LUA_RE.match(d["dir"]))
        self.assertEqual(d["nonce"], nonce)
        self.assertRegex(nonce, r"^[0-9a-f]{16}$")
        self.assertRegex(d["created_utc"], r"^\d{8}T\d{6}Z$")
        self.assertEqual(d["created_utc"], "20270115T080000Z")
        self.assertEqual(rd.read_flag(self.game), d)
        self.assertFalse(list(p.parent.glob("*.tmp")))
        self.assertEqual(rd.remove_flag(self.game, nonce), "removed")
        self.assertIsNone(rd.read_flag(self.game))
        self.assertEqual(rd.remove_flag(self.game, nonce), "absent")

    def test_nonce_semantics(self):
        n1 = rd.write_flag(self.game, "win64_ap_p1")
        with self.assertRaises(rd.RedirectError):
            rd.write_flag(self.game, "win64_ap_p2")  # a flag exists
        self.assertEqual(rd.read_flag(self.game)["nonce"], n1)
        self.assertEqual(rd.remove_flag(self.game, "0" * 16), "kept_foreign")
        self.assertEqual(rd.read_flag(self.game)["nonce"], n1)
        n2 = rd.write_flag(self.game, "win64_ap_p2", replace_stale=True)
        self.assertNotEqual(n1, n2)
        self.assertEqual(rd.read_flag(self.game)["dir"], "./win64_ap_p2")
        self.assertEqual(rd.remove_flag(self.game), "removed")  # recovery: nonce=None removes whatever is there
        self.assertEqual(rd.remove_flag(self.game), "absent")

    def test_atomic_write_keeps_old_flag_on_failure(self):
        n1 = rd.write_flag(self.game, "win64_ap_p1")
        with mock.patch("launcher.redirect.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                rd.write_flag(self.game, "win64_ap_p2", replace_stale=True)
        self.assertEqual(rd.read_flag(self.game)["nonce"], n1)  # never a half-written flag at the real path

    def test_uses_fsync_and_replace(self):
        with mock.patch("launcher.redirect.os.fsync") as fs, \
                mock.patch("launcher.redirect.os.replace", wraps=os.replace) as rp:
            rd.write_flag(self.game, "win64_ap_p1")
        self.assertTrue(fs.called)
        self.assertEqual(rp.call_count, 1)

    def test_bad_names_refused(self):
        for bad in ("win64_save", "./win64_ap_p1", "win64_ap_", "x"):
            with self.assertRaises(rd.RedirectError):
                rd.write_flag(self.game, bad)
        self.assertIsNone(rd.read_flag(self.game))

    def test_invalid_flag_is_reported_and_removable(self):
        p = rd.flag_path(self.game)
        p.parent.mkdir(parents=True)
        p.write_bytes(b"{not json")
        self.assertTrue(rd.read_flag(self.game)["invalid"])
        with self.assertRaises(rd.RedirectError):
            rd.write_flag(self.game, "win64_ap_p1")
        self.assertEqual(rd.remove_flag(self.game, "x"), "kept_foreign")
        self.assertEqual(rd.remove_flag(self.game), "removed")


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.root = t / "remote"
        (self.root / "win64_save").mkdir(parents=True)
        (self.root / "win64_save" / "data001.bin").write_bytes(b"real")
        os.utime(self.root / "win64_save" / "data001.bin", (1000, 1000))
        self.real = tree(self.root / "win64_save")
        self.tpl = t / "tpl"
        (self.tpl / "sub").mkdir(parents=True)
        (self.tpl / "data001.bin").write_bytes(b"tpl-one")
        (self.tpl / "sub" / "x.bin").write_bytes(b"tpl-x")
        (self.tpl / "manifest.sha256").write_text("ignored")

    def test_empty_source(self):
        r = rd.ensure_ap_folder(self.root, "win64_ap_p1", "empty")
        self.assertEqual((r["created"], r["seeded"], r["files"]), (True, False, 0))
        self.assertTrue((self.root / "win64_ap_p1").is_dir())
        self.assertEqual(list((self.root / "win64_ap_p1").iterdir()), [])
        self.assertEqual(tree(self.root / "win64_save"), self.real)

    def test_template_copied_once_and_verified(self):
        r = rd.ensure_ap_folder(self.root, "win64_ap_p1", self.tpl)
        self.assertEqual((r["seeded"], r["files"]), (True, 2))
        ap = self.root / "win64_ap_p1"
        self.assertEqual((ap / "data001.bin").read_bytes(), b"tpl-one")
        self.assertEqual((ap / "sub" / "x.bin").read_bytes(), b"tpl-x")
        self.assertFalse((ap / "manifest.sha256").exists())
        (ap / "data001.bin").write_bytes(b"played")
        r2 = rd.ensure_ap_folder(self.root, "win64_ap_p1", self.tpl)  # non-empty: untouched
        self.assertEqual((r2["created"], r2["seeded"]), (False, False))
        self.assertEqual((ap / "data001.bin").read_bytes(), b"played")
        self.assertEqual(tree(self.root / "win64_save"), self.real)

    def test_missing_template_refused(self):
        with self.assertRaises(rd.RedirectError):
            rd.ensure_ap_folder(self.root, "win64_ap_p1", self.root / "nope")

    def test_never_touches_win64_save(self):
        for bad in ("win64_save", "win64_ap_", "../win64_save", "win64_ap_a/../../win64_save"):
            with self.assertRaises(rd.RedirectError):
                rd.ensure_ap_folder(self.root, bad, self.tpl)
            with self.assertRaises(rd.RedirectError):
                rd.snapshot_ap_folder(mock.Mock(), "p1", self.root, bad)
        self.assertEqual(tree(self.root / "win64_save"), self.real)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["win64_save"])

    def test_verification_failure_is_loud(self):
        with mock.patch("launcher.redirect._sha", side_effect=["a", "b"] * 5):
            with self.assertRaises(rd.RedirectError):
                rd.ensure_ap_folder(self.root, "win64_ap_p1", self.tpl)

    def test_quiet_age(self):
        self.assertIsNone(rd.quiet_age(self.root, "win64_ap_none", 5000))
        rd.ensure_ap_folder(self.root, "win64_ap_p1", self.tpl)
        for p in (self.root / "win64_ap_p1").rglob("*"):
            if p.is_file():
                os.utime(p, (1000, 1000))
        self.assertEqual(rd.quiet_age(self.root, "win64_ap_p1", 1004), 4)

    def test_snapshot_makes_verified_gen_and_keeps_live(self):
        class P:
            def game_processes(self): return []
            def running_app_id(self): return 0
            def cloud_confirmed(self, pid): return True
        home = Path(self.tmp.name) / "home"
        sm = saves_mod.SaveManager(self.root.parent, home, P())
        self.assertEqual(sm.init_library("p1", "empty"), 0)
        rd.ensure_ap_folder(self.root, "win64_ap_p1", self.tpl)
        before = tree(self.root / "win64_ap_p1")
        n = rd.snapshot_ap_folder(sm, "p1", self.root, "win64_ap_p1")
        self.assertEqual(n, 1)
        self.assertEqual(set(sm.verify_gen("p1", 1)), {"data001.bin", "sub/x.bin"})
        self.assertEqual(tree(self.root / "win64_ap_p1"), before)
        self.assertEqual(tree(self.root / "win64_save"), self.real)
        with self.assertRaises(rd.RedirectError):
            rd.snapshot_ap_folder(sm, "p1", self.root, "win64_ap_missing")


def status(nonce, state, **extra):
    """A save_redirect_status.json body the way the Lua module writes it (real shape)."""
    return {"schema": rd.STATUS_SCHEMA, "state": state, "enabled": True,
            "flag": {"nonce": nonce, "dir": "./win64_ap_pool1", "present": True}, **extra}


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.game = Path(self.tmp.name) / "game"

    def write(self, body):
        p = rd.status_path(self.game)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")

    def test_path_matches_the_lua_module(self):
        lua = (ROOT / "lua" / "autorun" / "pragmata_ap_save_redirect.lua").read_text(encoding="utf-8")
        self.assertIn('STATUS_PATH = "pragmata_ap/save_redirect_status.json"', lua)
        self.assertIn(f'STATUS_SCHEMA = "{rd.STATUS_SCHEMA}"', lua)
        self.assertEqual(rd.status_path(self.game).relative_to(self.game).as_posix(),
                         "reframework/data/pragmata_ap/save_redirect_status.json")

    def test_read_status_absent_torn_and_ok(self):
        self.assertIsNone(rd.read_status(self.game))
        self.write('{"schema": "pragmata.save_red')  # a torn direct overwrite
        self.assertIsNone(rd.read_status(self.game))
        self.write(status("n1", "applied", applied=True))
        self.assertEqual(rd.read_status(self.game)["state"], "applied")

    def test_verdicts(self):
        v = rd.redirect_verdict
        self.assertEqual(v(status("n1", "applied", applied=True), "n1"), "applied")
        self.assertEqual(v(status("n1", "already_set", applied=True), "n1"), "applied")
        self.assertEqual(v(status("n1", "starting"), "n1"), "pending")
        for bad in ("refused_late_load", "refused", "readback_mismatch", "stale_flag", "inactive", "error"):
            self.assertEqual(v(status("n1", bad), "n1"), "refused", bad)
        self.assertEqual(v(status("n1", "applied"), "n1"), "refused")  # 'applied' without applied=true is not trusted
        self.assertIsNone(v(status("old", "applied", applied=True), "n1"))  # a previous boot's report
        self.assertIsNone(v(status("n1", "applied", applied=True), None))
        self.assertIsNone(v({**status("n1", "applied", applied=True), "schema": "other/1"}, "n1"))
        self.assertIsNone(v(None, "n1"))
        self.assertIsNone(v({"schema": rd.STATUS_SCHEMA, "state": "inactive"}, "n1"))  # no flag block

    def test_measured_refusal_body(self):
        # a real report: late load behind a REFramework error dialog
        body = {"before": "./win64_save", "enabled": True, "flag": {"age_s": 143, "dir": "./win64_ap_pool1",
                "nonce": "4ffc3f5766166907", "present": True}, "load_clock": 131.96, "reason": "late_load",
                "schema": "pragmata.save_redirect_status/1", "set_calls": 0, "state": "refused_late_load"}
        self.assertEqual(rd.redirect_verdict(body, "4ffc3f5766166907"), "refused")


class LiveBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.live, self.backup, self.aside = t / "remote" / "win64_save", t / "bk" / "sid1", t / "bk" / "sid1-displaced"
        self.live.mkdir(parents=True)
        for i, n in enumerate(("data00-1.bin", "data000.bin", "data005Slot.bin")):
            (self.live / n).write_bytes(n.encode() * (i + 1))
            os.utime(self.live / n, (1765000000 + i, 1765000000 + i))
        self.before = tree(self.live)

    def test_backup_compare_and_noop(self):
        m = rd.backup_live(self.live, self.backup)
        self.assertEqual(sorted(m), ["data00-1.bin", "data000.bin", "data005Slot.bin"])
        self.assertEqual(json.loads((self.backup / "manifest.json").read_text()), m)
        self.assertEqual(rd.compare_live(self.live, m), {"changed": [], "missing": [], "extra": []})
        self.assertEqual(tree(self.live), self.before)  # backup is read-only on the live folder
        with self.assertRaises(rd.RedirectError):
            rd.backup_live(self.live, self.backup)  # never overwrites an existing backup

    def test_restore_puts_back_exactly_and_keeps_changed_copies(self):
        m = rd.backup_live(self.live, self.backup)
        (self.live / "data000.bin").write_bytes(b"autosave written on the normal saves")  # size changes too
        (self.live / "data001Slot.bin").write_bytes(b"a new slot")
        (self.live / "data005Slot.bin").unlink()
        diff = rd.compare_live(self.live, m)
        self.assertEqual(diff, {"changed": ["data000.bin"], "missing": ["data005Slot.bin"],
                                "extra": ["data001Slot.bin"]})
        res = rd.restore_live(self.live, self.backup, m, self.aside)
        self.assertEqual(tree(self.live), self.before)  # bytes AND mtimes back
        self.assertTrue(res["size_changed"])
        self.assertEqual((self.aside / "data000.bin").read_bytes(), b"autosave written on the normal saves")
        self.assertEqual((self.aside / "data001Slot.bin").read_bytes(), b"a new slot")
        self.assertFalse((self.aside / "data005Slot.bin").exists())

    def test_same_size_change_is_not_a_size_change(self):
        m = rd.backup_live(self.live, self.backup)
        n = len((self.live / "data000.bin").read_bytes())
        (self.live / "data000.bin").write_bytes(b"z" * n)
        self.assertFalse(rd.restore_live(self.live, self.backup, m, self.aside)["size_changed"])
        self.assertEqual(tree(self.live), self.before)

    def test_corrupt_backup_refuses_before_touching_live(self):
        m = rd.backup_live(self.live, self.backup)
        (self.live / "data000.bin").write_bytes(b"changed")
        changed = tree(self.live)
        (self.backup / "data00-1.bin").write_bytes(b"bit rot")
        with self.assertRaises(rd.RedirectError):
            rd.restore_live(self.live, self.backup, m, self.aside)
        self.assertEqual(tree(self.live), changed)
        self.assertFalse(self.aside.exists())


if __name__ == "__main__":
    unittest.main()
