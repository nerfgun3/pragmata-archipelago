import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import bugreport as br  # noqa: E402

NOW = dt.datetime(2026, 12, 16, 10, 0, 0, tzinfo=dt.timezone.utc)
PW = "hunter2-secret"


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        r = Path(self.td.name)
        self.home, self.repo, self.game = r / "home", r / "repo", r / "game"
        self.sess, self.run_dir = r / "home" / "sessions" / "s1", r / "run1"
        for d in (self.home, self.repo, self.game, self.sess, self.run_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.game / "re2_framework_log.txt").write_text("log line C:\\Users\\Alice\\x\n", encoding="utf-8")
        (self.game / "re2_framework_log.prev.txt").write_text("prev\n", encoding="utf-8")
        (self.sess / "state.json").write_text(json.dumps({"scope": {"seed": "123", "slot": "P"}}), encoding="utf-8")
        (self.sess / "events.jsonl").write_text('{"a":1}\n', encoding="utf-8")
        (self.sess / "swap.json").write_text('{"real_manifest":{}}', encoding="utf-8")
        argv = ["py", "--operator-attestation", "I agree " + PW, "--operator-authorization-ref", "launcher-s1",
                "--password-env", "X"]
        (self.sess / "runner.json").write_text(json.dumps({"argv": argv, "run_dir": str(self.run_dir),
                                                           "token": "TOK"}), encoding="utf-8")
        (self.sess / "runner.stdout.log").write_text("out\n", encoding="utf-8")
        (self.run_dir / "run_log.jsonl").write_text('{"e":1}\n', encoding="utf-8")
        (self.run_dir / "status.json").write_text("{}", encoding="utf-8")
        (self.run_dir / "summary.json").write_text("{}", encoding="utf-8")
        (self.sess / "journal.sqlite").write_bytes(b"SQLite")
        (self.sess / "service.json").write_text('{"token":"T"}', encoding="utf-8")
        (self.sess / "session.lock").write_text("lock", encoding="utf-8")
        (self.sess / "a.bin").write_bytes(b"\x00\x01")
        (self.home / "service.json").write_text('{"token":"T"}', encoding="utf-8")
        jd = self.repo / "runtime" / "v3-sessions" / "123-P"
        jd.mkdir(parents=True)
        con = sqlite3.connect(jd / "journal.sqlite")
        con.executescript("""
            CREATE TABLE accepted_events(event_key TEXT, location_id INTEGER, item_id INTEGER, accepted_at REAL);
            CREATE TABLE receipts(idx INTEGER, item_id INTEGER, location_id INTEGER, received_at REAL);
            CREATE TABLE deliveries(delivery_id INTEGER, receipt_idx INTEGER, item_id INTEGER, state TEXT,
                                    intent_at REAL, resolved_at REAL);
            CREATE TABLE quarantine(kind TEXT);
            INSERT INTO receipts VALUES(0, 200, 100, 2.0);""")
        con.commit()
        con.close()

    def collect(self, **kw):
        kw.setdefault("redact", [PW])
        return br.collect(home=self.home, repo=self.repo, game_dir=self.game, session_dir=self.sess,
                          now=NOW, **kw)

    def read(self, p):
        with zipfile.ZipFile(p) as z:
            return {n: z.read(n) for n in z.namelist()}


class T(Base):
    def test_basic_contents_and_manifest(self):
        p = self.collect()
        self.assertEqual(p.parent, self.home / "reports")
        self.assertEqual(p.name, "pragmata-ap-report-20261216T100000Z.zip")
        z = self.read(p)
        for n in ("manifest.json", "game/re2_framework_log.txt", "game/re2_framework_log.prev.txt",
                  "session/state.json", "session/events.jsonl", "session/swap.json", "session/runner.json",
                  "session/runner.stdout.log", "run/run_log.jsonl", "run/status.json", "run/summary.json",
                  "session/journal_summary.txt"):
            self.assertIn(n, z)
        m = json.loads(z["manifest.json"])
        self.assertTrue(all(len(e["sha256"]) == 64 for e in m["included"]))
        self.assertIn("redaction_counts", m)
        self.assertEqual(set(m["versions"]), {"launcher", "world", "catalog"})

    def test_redactions(self):
        z = self.read(self.collect())
        rj = z["session/runner.json"].decode()
        self.assertNotIn(PW, rj)
        self.assertNotIn("I agree", rj)
        self.assertNotIn("launcher-s1", rj)
        self.assertNotIn("TOK", rj)
        self.assertIn(br.REDACTED, rj)
        self.assertNotIn("Alice", z["game/re2_framework_log.txt"].decode())
        for n, d in z.items():
            self.assertNotIn(PW.encode(), d, n)

    def test_username_spellings(self):
        r = br._Redactor([])
        for s in ("C:\\Users\\Bob\\a", "c:/users/Bob/a", "C:\\\\Users\\\\Bob\\\\a", "C:/USERS/Bob/a"):
            self.assertNotIn("Bob", r.apply(s), s)
        r2 = br._Redactor([])
        r2.username = "Carol"
        self.assertNotIn("carol", r2.apply("hi CAROL and carol"))

    def test_steam_id(self):
        r = br._Redactor([])
        for s in ("userdata/123456789/3357650", "userdata\\123456789\\x", "userdata\\\\123456789\\\\x"):
            self.assertNotIn("123456789", r.apply(s), s)
        self.assertEqual(r.counts["steam_id"], 3)

    def test_attestation_forms(self):
        r = br._Redactor([])
        for s in ('--operator-attestation "some text here" --x', "--operator-attestation=abc",
                  "--operator-attestation some text --next", '"--operator-attestation", "secret words"',
                  "--operator-authorization-ref launcher-x"):
            out = r.apply(s)
            self.assertNotIn("secret", out)
            self.assertNotIn("some text", out)
            self.assertNotIn("launcher-x", out)
            self.assertNotIn("abc", out)
        self.assertEqual(r.apply("--operator-attestation some text --next"),
                         "--operator-attestation <redacted> --next")

    def test_extra_personal_data_forms(self):
        a = br._Redactor([])
        a.computer = "MYRIG-PC"
        txt = ('{"password": "hunter2", "x": 1} ws://bob:s3cret@archipelago.gg:38281 id 76561198012345678 '
               'on myrig-pc at 192.168.1.20 and 10.0.0.5 and 172.20.3.4 but host 127.0.0.1 archipelago.gg stay')
        out = a.apply(txt)
        for gone in ("hunter2", "s3cret", "bob:", "76561198012345678", "192.168.1.20", "10.0.0.5", "172.20.3.4",
                     "MYRIG-PC", "myrig-pc"):
            self.assertNotIn(gone, out)
        self.assertIn("127.0.0.1", out)
        self.assertIn("archipelago.gg:38281", out)
        self.assertIn("172.20.3.4".replace("172.20.3.4", "<lan-ip>"), out)

    def test_profile_folder_with_spaces_and_more_forms(self):
        from unittest import mock
        r = br._Redactor([])
        r.username = ""
        for s in ("C:\\Users\\Max Mustermann\\AppData", "c:/USERS/Max Mustermann/x", "C:\\\\Users\\\\Max Mustermann\\\\x"):
            o = r.apply(s)
            self.assertNotIn("Max", o, s)
            self.assertNotIn("Mustermann", o, s)
        with mock.patch.dict(os.environ, {"USERPROFILE": "D:\\Profiles\\Erika Muster", "ONEDRIVE": "D:\\Erika\\OneDrive - Contoso"}):
            r2 = br._Redactor([])
        o = r2.apply("open D:/Elsewhere/Erika Muster/f and OneDrive - Contoso here")
        self.assertNotIn("Erika", o)
        self.assertNotIn("Contoso", o)
        r3 = br._Redactor([])
        o = r3.apply("password=hunter2 --password hunter3 {'password': 'hunter4'} ws://bob:p@ss@host.example:1/x "
                     "SteamID: 123456789 steamid=76561198012345678 ip 100.64.1.2 and 100.128.0.1")
        for gone in ("hunter2", "hunter3", "hunter4", "p@ss", "ss@", "123456789", "76561198012345678", "100.64.1.2"):
            self.assertNotIn(gone, o)
        self.assertIn("100.128.0.1", o)               # outside 100.64.0.0/10
        self.assertIn("host.example:1/x", o)
        self.assertIn("--password-env X", br._Redactor([]).apply("--password-env X"))

    def test_token_field(self):
        r = br._Redactor([])
        self.assertEqual(r.apply('{"token": "abc"}'), '{"token": "<redacted>"}')
        self.assertEqual(r.counts["token"], 1)

    def test_excluded_never_zipped(self):
        z = self.read(self.collect())
        for n in z:
            low = n.lower()
            self.assertFalse(low.endswith(".bin") or "sqlite" in low or "service.json" in low or "session.lock" in low)
        # even when handed directly
        self.assertTrue(br._excluded("journal.sqlite-wal"))
        self.assertTrue(br._excluded("x.BIN"))
        self.assertTrue(br._excluded("session.lock"))

    def test_caps(self):
        (self.game / "re2_framework_log.txt").write_bytes(b"A" * 100 + b"B" * br.LOG_CAP)
        (self.run_dir / "run_log.jsonl").write_bytes(b"C" * (br.RUN_LOG_CAP + 50))
        z = self.read(self.collect())
        self.assertEqual(z["game/re2_framework_log.txt"], b"B" * br.LOG_CAP)
        self.assertEqual(len(z["run/run_log.jsonl"]), br.RUN_LOG_CAP)

    def test_observer_optin_and_cap(self):
        od = self.game / "reframework" / "data" / "pragmata_ap"
        od.mkdir(parents=True)
        (od / "observer.json").write_text('{"x":1}', encoding="utf-8")
        self.assertNotIn("game/observer.json", self.read(self.collect()))
        self.assertIn("game/observer.json", self.read(self.collect(include_observer=True, out_dir=self.home / "r2")))
        (od / "observer.json").write_bytes(b" " * (br.OBSERVER_CAP + 1))
        p = self.collect(include_observer=True, out_dir=self.home / "r3")
        z = self.read(p)
        self.assertNotIn("game/observer.json", z)
        self.assertTrue(any(s["name"] == "game/observer.json" for s in json.loads(z["manifest.json"])["skipped"]))

    def test_missing_optional_recorded(self):
        (self.run_dir / "summary.json").unlink()
        (self.game / "re2_framework_log.prev.txt").unlink()
        z = self.read(self.collect())
        sk = {s["name"] for s in json.loads(z["manifest.json"])["skipped"]}
        self.assertIn("run/summary.json", sk)
        self.assertIn("game/re2_framework_log.prev.txt", sk)

    def test_no_session(self):
        p = br.collect(home=self.home, repo=self.repo, game_dir=self.game, now=NOW)
        sk = {s["name"] for s in json.loads(self.read(p)["manifest.json"])["skipped"]}
        self.assertIn("session/", sk)

    def test_no_overwrite(self):
        p1 = self.collect()
        before = p1.read_bytes()
        p2 = self.collect()
        self.assertNotEqual(p1, p2)
        self.assertEqual(p1.read_bytes(), before)

    def test_binary_skipped(self):
        (self.sess / "events.jsonl").write_bytes(b"ab\x00cd")
        z = self.read(self.collect())
        self.assertNotIn("session/events.jsonl", z)

    def test_install_records_newest_five(self):
        d = self.home / "install" / "records"
        d.mkdir(parents=True)
        for i in range(7):
            f = d / f"install-{i}.json"
            f.write_text("{}", encoding="utf-8")
            os.utime(f, (1000 + i, 1000 + i))
        z = self.read(self.collect())
        names = sorted(n for n in z if n.startswith("install/records/"))
        self.assertEqual(names, [f"install/records/install-{i}.json" for i in range(2, 7)])

    def test_journal_summary_needs_no_session_inspect(self):
        # the journal is dumped in-process
        self.assertFalse((self.repo / "tools" / "session_inspect.py").exists())
        z = self.read(self.collect())
        self.assertIn("receipts: 1", z["session/journal_summary.txt"].decode())
        self.assertFalse((self.repo / "runtime" / "bugreport-tmp").exists())

    def test_missing_journal_is_skipped(self):
        (self.repo / "runtime" / "v3-sessions" / "123-P" / "journal.sqlite").unlink()
        z = self.read(self.collect())
        self.assertNotIn("session/journal_summary.txt", z)
        sk = json.loads(z["manifest.json"])["skipped"]
        self.assertTrue(any(s["name"] == "session/journal_summary.txt" and s["reason"] for s in sk))

    def test_summary_text(self):
        t = br.summary_text(self.collect())
        self.assertIn("manifest.json", t)
        self.assertIn("Check the file before you share it", t)
        self.assertIn("KiB", t)


if __name__ == "__main__":
    unittest.main()
