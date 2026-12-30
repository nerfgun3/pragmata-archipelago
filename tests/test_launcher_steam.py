import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from launcher import steam  # noqa: E402


def fake_reg(values):
    return lambda hive, path, name: values.get((path, name))


class SteamRestartCmdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sp = Path(self.tmp.name)
        self.lay = steam.SteamLayout(self.sp, 1, self.sp, self.sp, self.sp)

    def test_shutdown_and_start_command_lines(self):
        (self.sp / "steam.exe").write_bytes(b"")
        got = []
        self.assertEqual(steam.shutdown_steam(self.lay, run=got.append), "exe")
        steam.start_steam(self.lay, run=got.append)
        self.assertEqual(got, [[str(self.sp / "steam.exe"), "-shutdown"], [str(self.sp / "steam.exe")]])

    def test_shutdown_falls_back_to_url(self):
        urls = []
        ran = []
        self.assertEqual(steam.shutdown_steam(self.lay, run=ran.append, opener=urls.append), "url")
        self.assertEqual((urls, ran), (["steam://exit"], []))

    def test_start_without_exe_raises(self):
        with self.assertRaises(steam.SteamError):
            steam.start_steam(self.lay, run=lambda c: None)

    def test_steam_ready(self):
        k = steam.STEAM_KEY + "\\ActiveProcess"
        self.assertTrue(steam.steam_ready(fake_reg({(k, "pid"): 99, (k, "ActiveUser"): 5})))
        self.assertFalse(steam.steam_ready(fake_reg({(k, "pid"): 0, (k, "ActiveUser"): 5})))
        self.assertFalse(steam.steam_ready(fake_reg({(k, "pid"): 99, (k, "ActiveUser"): 0})))
        self.assertFalse(steam.steam_ready(fake_reg({})))


class VdfTests(unittest.TestCase):
    def test_nested_comments_escapes(self):
        t = '''// c
"root" { "a" "1" // tail
  "p" "F:\\\\Lib" "q" "say \\"hi\\""
  "sub" { "k" "v" "deep" { "x" "y" } }
}'''
        d = steam.parse_vdf(t)["root"]
        self.assertEqual(d["a"], "1")
        self.assertEqual(d["p"], "F:\\Lib")
        self.assertEqual(d["q"], 'say "hi"')
        self.assertEqual(d["sub"]["deep"]["x"], "y")

    def test_unterminated_raises(self):
        with self.assertRaises(ValueError):
            steam.parse_vdf('"a" "b')


def acf(**kw):
    d = {"StateFlags": "4", "buildid": "26641706", "TargetBuildID": "26641706", "UpdateResult": "0",
         "BytesToDownload": "186565696", "BytesDownloaded": "186565696",
         "BytesToStage": "418896264", "BytesStaged": "418896264"}
    d.update(kw)
    body = "".join(f'\t"{k}"\t\t"{v}"\n' for k, v in d.items() if v is not None)
    return '"AppState"\n{\n\t"appid"\t\t"3357650"\n' + body + "}\n"


class UpdateStateTests(unittest.TestCase):
    def setUp(self):
        sp = Path("X:/steam")
        self.lay = steam.SteamLayout(sp, 1, sp, sp, sp / "steamapps" / "common" / "PRAGMATA")

    def state(self, text, seen=None):
        def reader(p):
            if seen is not None:
                seen.append(p)
            return text
        return steam.app_update_state(self.lay, reader=reader)

    def test_finished_update_is_not_pending(self):
        seen = []
        r = self.state(acf(), seen)
        self.assertFalse(r["pending"])
        self.assertEqual((r["buildid"], r["target_buildid"], r["state_flags"]), ("26641706", "26641706", 4))
        self.assertEqual(seen[0], Path("X:/steam/steamapps/appmanifest_3357650.acf"))

    def test_target_build_differs(self):
        r = self.state(acf(TargetBuildID="26700000"))
        self.assertTrue(r["pending"])
        self.assertIn("26700000", r["reason"])

    def test_state_flags_not_four(self):
        for flags, word in (("6", "update required"), ("1026", "update started"), ("1048582", "downloading"),
                            ("2097156", "staging"), ("516", "update paused")):
            r = self.state(acf(StateFlags=flags))
            self.assertTrue(r["pending"], flags)
            self.assertIn(word, r["reason"])

    def test_bytes_outstanding(self):
        self.assertTrue(self.state(acf(BytesDownloaded="100"))["pending"])
        self.assertTrue(self.state(acf(BytesStaged="0"))["pending"])

    def test_unreadable_or_garbage_is_unknown_not_pending(self):
        for text in (None, "", '"AppState" {', "no vdf here"):
            r = self.state(text)
            self.assertFalse(r["pending"], text)
            self.assertEqual(r["reason"], "unknown")

    def test_falls_back_to_steam_path_manifest(self):
        seen = []
        steam.app_update_state(self.lay, reader=lambda p: seen.append(p))
        self.assertEqual(len(seen), 2)


class DetectTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.steam = root / "Steam"
        self.lib2 = root / "Lib2"
        (self.steam / "steamapps").mkdir(parents=True)
        (self.steam / "userdata" / "111").mkdir(parents=True)
        (self.steam / "userdata" / "222").mkdir(parents=True)
        (self.lib2 / "steamapps" / "common" / "PRAGMATA").mkdir(parents=True)
        p2 = str(self.lib2).replace("\\", "\\\\")
        p1 = str(self.steam).replace("\\", "\\\\")
        (self.steam / "steamapps" / "libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n"0" { "path" "%s" "apps" { "228980" "1" } }\n'
            '"1" { "path" "%s" "apps" { "3357650" "999" } }\n}\n' % (p1, p2))
        (self.lib2 / "steamapps" / "appmanifest_3357650.acf").write_text(
            '"AppState" { "appid" "3357650" "installdir" "PRAGMATA" }')
        self.base = {(steam.STEAM_KEY, "SteamPath"): str(self.steam),
                     (steam.STEAM_KEY + r"\ActiveProcess", "ActiveUser"): 111}

    def test_detect(self):
        lay = steam.detect(fake_reg(self.base))
        self.assertEqual(lay.user_id, 111)
        self.assertEqual(lay.game_dir, self.lib2 / "steamapps" / "common" / "PRAGMATA")
        self.assertEqual(lay.app_dir, self.steam / "userdata" / "111" / "3357650")
        self.assertEqual(lay.save_dir, lay.app_dir / "remote" / "win64_save")
        self.assertEqual(lay.app_id, 3357650)

    def test_active_user_zero_lists_ids(self):
        self.base[(steam.STEAM_KEY + r"\ActiveProcess", "ActiveUser")] = 0
        with self.assertRaises(steam.SteamError) as cm:
            steam.detect(fake_reg(self.base))
        self.assertIn("111", str(cm.exception))
        self.assertIn("222", str(cm.exception))

    def test_overrides(self):
        self.base[(steam.STEAM_KEY + r"\ActiveProcess", "ActiveUser")] = 0
        gd = Path(self.td.name) / "elsewhere"
        lay = steam.detect(fake_reg(self.base), {"user_id": 222, "game_dir": gd})
        self.assertEqual(lay.user_id, 222)
        self.assertEqual(lay.game_dir, gd)

    def test_not_installed(self):
        (self.steam / "steamapps" / "libraryfolders.vdf").write_text('"libraryfolders" { "0" { "path" "x" "apps" { "1" "2" } } }')
        with self.assertRaises(steam.SteamError):
            steam.detect(fake_reg(self.base))

    def test_running_app_id(self):
        self.assertEqual(steam.running_app_id(fake_reg({(steam.STEAM_KEY, "RunningAppID"): 3357650})), 3357650)
        self.assertEqual(steam.running_app_id(fake_reg({})), 0)


TL = ('INFO: Keine Aufgaben\r\n'
      '"System Idle Process","0","Services","0","8 K"\r\n'
      '"steam.exe","1234","Console","1","90.000 K"\r\n'
      '"PRAGMATA.exe","4321","Console","1","5.000.000 K"\r\n'
      '"CrashReport.EXE","99","Console","1","1 K"\r\n'
      '"Some App Name.exe","7","Console","1","1 K"\r\n').encode("utf-8")


class ProcessTests(unittest.TestCase):
    def test_game_processes(self):
        self.assertEqual(steam.game_processes(lambda: TL), [("PRAGMATA.exe", 4321), ("CrashReport.EXE", 99)])

    def test_steam_running(self):
        self.assertTrue(steam.steam_running(lambda: TL))
        self.assertFalse(steam.steam_running(lambda: b'"a.exe","1","c","1","1 K"\r\n'))

    def test_bad_bytes_ok(self):
        raw = b'"\xe4.exe","5","Dienste","0","1 K"\r\n"PRAGMATA.exe","6","c","1","1 K"\r\n'
        self.assertEqual(steam.game_processes(lambda: raw), [("PRAGMATA.exe", 6)])

    def test_probe_errors(self):
        for run in (lambda: b"", lambda: b"  \r\n", lambda: b"INFO: nothing\r\n"):
            with self.assertRaises(steam.ProbeError):
                steam.game_processes(run)

        def boom():
            raise OSError("no tasklist")
        with self.assertRaises(steam.ProbeError):
            steam.steam_running(boom)


class LaunchTests(unittest.TestCase):
    def test_launch(self):
        seen = []
        steam.launch_game(seen.append)
        self.assertEqual(seen, ["steam://rungameid/3357650"])


class CloudTests(unittest.TestCase):
    LAY = steam.SteamLayout(Path("S"), 5, Path("a"), Path("s"), Path("g"))

    def vdf(self, body):
        return ('"UserRoamingConfigStore" { "Software" { "Valve" { "Steam" { "apps" { "3357650" { %s } "1" { "cloudenabled" "1" } } } } } }' % body)

    def test_states(self):
        for body, state in (('"cloudenabled" "0"', "off"), ('"cloudenabled" "1"', "on"), ('"x" "y"', "unknown")):
            r = steam.cloud_status(self.LAY, lambda p, b=body: self.vdf(b))
            self.assertEqual(r["state"], state)
            self.assertTrue(r["evidence"])

    def test_missing_and_bad(self):
        self.assertEqual(steam.cloud_status(self.LAY, lambda p: None)["state"], "unknown")
        self.assertEqual(steam.cloud_status(self.LAY, lambda p: '"a" "b')["state"], "unknown")


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.lay = steam.SteamLayout(self.root, 7, self.root / "a", self.root / "s", self.root / "g")
        self.dir = self.root / "userdata" / "7" / "760" / "remote" / "3357650" / "screenshots"

    def put(self, name, mtime, content=b"x"):
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / name
        p.write_bytes(content)
        os.utime(p, (mtime, mtime))
        return p

    def test_dir_path(self):
        self.assertEqual(steam.screenshot_dir(self.lay), self.dir)

    def test_none_when_missing_or_empty(self):
        self.assertIsNone(steam.latest_screenshot(self.lay))
        self.dir.mkdir(parents=True)
        self.assertIsNone(steam.latest_screenshot(self.lay))

    def test_newest_image_wins_and_others_ignored(self):
        self.put("a.jpg", 1000)
        newest = self.put("b.PNG", 3000)
        self.put("c.txt", 5000)
        self.put("d.jpg", 2000)
        (self.dir / "thumbnails").mkdir()
        self.assertEqual(steam.latest_screenshot(self.lay), newest)

    def test_subfolder_images_not_considered(self):
        self.put("a.jpg", 1000)
        sub = self.dir / "thumbnails"
        sub.mkdir()
        (sub / "t.jpg").write_bytes(b"t")
        os.utime(sub / "t.jpg", (9000, 9000))
        self.assertEqual(steam.latest_screenshot(self.lay), self.dir / "a.jpg")


class CloudIndexTests(unittest.TestCase):
    A = "[AppID 3357650]"

    def rd(self, prev, cur):
        files = {"cloud_log.previous.txt": prev, "cloud_log.txt": cur}
        return lambda p: files.get(p.name)

    def test_last_init_block_only_and_other_apps(self):
        import datetime as dt
        cur = ("[2026-12-16 10:00:00] " + self.A + " Starting sync (init,)\r\n"
               "[2026-12-16 10:00:01] " + self.A + " File is in sync old/data000.bin\r\n"
               "[2026-12-16 11:00:00] [AppID 999] Starting sync (init,)\r\n"
               "[2026-12-16 11:00:01] [AppID 999] File is in sync other/x.bin\r\n"
               "garbage line\r\n"
               "[2026-12-16 12:00:00] " + self.A + " Starting sync (init,)\r\n"
               "[2026-12-16 12:00:01] " + self.A + " (eval,)\r\n"
               "[2026-12-16 12:00:02] " + self.A + " File is in sync win64_ap_x/data000.bin\r\n"
               "[2026-12-16 12:00:03] " + self.A + " Need to upload file win64_ap_x/data004Slot.bin\r\n"
               "[2026-12-16 12:00:04] " + self.A + " Need to download file win64_ap_x/zzz.bin\r\n"
               "[2026-12-16 12:30:00] " + self.A + " Starting sync (AC Launch,)\r\n")
        r = steam.cloud_index("S", reader=self.rd(None, cur))
        self.assertEqual(r["last_init"], dt.datetime(2026, 12, 16, 12, 0, 0))
        self.assertEqual(r["known"], {"win64_ap_x/data000.bin", "win64_ap_x/data004Slot.bin"})

    def test_previous_fallback_when_current_has_no_init(self):
        import datetime as dt
        prev = ("[2026-12-15 09:00:00] " + self.A + " Starting sync (init,)\n"
                "[2026-12-15 09:00:01] " + self.A + " File is in sync win64_save/data000.bin\n")
        cur = "[2026-12-16 09:00:01] " + self.A + " File is in sync win64_ap_y/data000.bin\n"
        r = steam.cloud_index("S", reader=self.rd(prev, cur))
        self.assertEqual(r["last_init"], dt.datetime(2026, 12, 15, 9, 0, 0))
        self.assertEqual(r["known"], {"win64_save/data000.bin", "win64_ap_y/data000.bin"})

    def test_new_pc_eval_scans_count_and_ac_launch_does_not(self):
        """Steam scanned with "(eval,)" at its start and on the Cloud toggle; the game
        launches only logged "AC Launch,Sync Disabled ... Watching 0 files". win64_ap_pool1 was created after the last
        eval, so the game could not load it ("Failed to load save data") and the launcher had said will_scan."""
        import datetime as dt
        a = self.A
        cur = (f"[2026-12-21 13:53:23] {a} Starting sync (eval,)\n"
               f"[2026-12-21 13:53:23] {a} File is in sync win64_save/data000.bin\n"
               f"[2026-12-21 13:53:23] {a} File is in sync win64_ap_pool2/data000.bin\n"
               f"[2026-12-21 13:55:30] {a} Starting sync (eval,)\n"
               f"[2026-12-21 13:55:31] {a} AutoCloud checking local state for user 123456789\n"
               f"[2026-12-21 13:55:31] {a} File is in sync win64_save/data000.bin\n"
               f"[2026-12-21 13:55:31] {a} File is in sync win64_ap_pool2/data000.bin\n"
               f"[2026-12-21 13:55:46] {a} Starting sync (AC Launch,Sync Disabled,)\n"
               f"[2026-12-21 13:55:46] {a} Running AutoCloud on launch. Looking for existing files to watch:\n"
               f"[2026-12-21 13:55:46] {a} AutoCloud done. Watching 0 files\n"
               f"[2026-12-21 14:48:32] {a} Starting sync (AC Launch,Sync Disabled,)\n"
               f"[2026-12-21 14:49:37] {a} Starting sync (AC Exit,Sync Disabled,)\n")
        r = steam.cloud_index("S", reader=self.rd(None, cur))
        self.assertEqual(r["last_init"], dt.datetime(2026, 12, 21, 13, 55, 30))
        self.assertEqual(r["known"], {"win64_save/data000.bin", "win64_ap_pool2/data000.bin"})
        lay = steam.SteamLayout(Path("S"), 1, Path("A"), Path("A/remote/win64_save"), Path("G"))
        started = dt.datetime(2026, 12, 21, 13, 53, 20)
        kn = steam.steam_knows(lay, "win64_ap_pool1", ["data000.bin"], index=r, start=started, exists=lambda p: True)
        self.assertEqual(kn["state"], "restart_needed")  # eval scans count; the AC launch ones do not
        self.assertEqual(steam.scan_state(lay, index=r, start=started)["state"], "scanned")
        kn2 = steam.steam_knows(lay, "win64_ap_pool2", ["data000.bin"], index=r, start=started, exists=lambda p: True)
        self.assertEqual(kn2["state"], "known")

    def test_unreadable_and_garbage(self):
        r = steam.cloud_index("S", reader=lambda p: None)
        self.assertFalse(r["readable"])
        r = steam.cloud_index("S", reader=self.rd("\x00\xff junk", "[bad] [AppID 3357650] Starting sync (init,)"))
        self.assertTrue(r["readable"])
        self.assertIsNone(r["last_init"])
        self.assertEqual(r["known"], set())


class SteamKnowsTests(unittest.TestCase):
    def setUp(self):
        import datetime as dt
        self.dt = dt
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.lay = steam.SteamLayout(root / "Steam", 1, root / "app", root / "app" / "remote" / "win64_save", root / "game")
        self.files = ["data000.bin", "data004Slot.bin"]
        d = self.lay.app_dir / "remote" / "win64_ap_pool1"
        d.mkdir(parents=True)
        for n in self.files:
            (d / n).write_bytes(b"x")
        self.init = dt.datetime(2026, 12, 16, 12, 0, 0)

    def k(self, known, start, init="default", **kw):
        init = self.init if init == "default" else init
        idx = {"last_init": init, "known": set(known), "readable": True}
        return steam.steam_knows(self.lay, "win64_ap_pool1", self.files, index=idx, start=start, **kw)

    def test_known(self):
        r = self.k({f"win64_ap_pool1/{n}" for n in self.files}, self.init.replace(hour=8))
        self.assertEqual(r["state"], "known")

    def test_restart_needed(self):
        r = self.k({"win64_ap_pool1/data000.bin"}, self.init.replace(hour=8))
        self.assertEqual(r["state"], "restart_needed")
        self.assertIn("has to restart once before your AP save can load", r["text"])

    def test_will_scan_when_steam_started_after_init_or_no_init(self):
        self.assertEqual(self.k(set(), self.init.replace(hour=13))["state"], "will_scan")
        self.assertEqual(self.k(set(), self.init.replace(hour=8), init=None)["state"], "will_scan")

    def test_unknown(self):
        self.assertEqual(self.k(set(), None)["state"], "unknown")
        idx = {"last_init": None, "known": set(), "readable": False}
        r = steam.steam_knows(self.lay, "win64_ap_pool1", self.files, index=idx, start=self.init)
        self.assertEqual(r["state"], "unknown")
        r = steam.steam_knows(self.lay, "win64_ap_nofolder", self.files, index={"last_init": None, "known": set()}, start=self.init)
        self.assertEqual(r["state"], "unknown")  # files not on disk


    def test_scan_state(self):
        def sc(start, init="default", readable=True):
            init = self.init if init == "default" else init
            return steam.scan_state(self.lay, index={"last_init": init, "known": set(), "readable": readable}, start=start)
        r = sc(self.init.replace(hour=8))
        self.assertEqual(r["state"], "scanned")
        self.assertEqual(r["steam_start"], self.init.replace(hour=8).isoformat())
        self.assertEqual(sc(self.init.replace(hour=13))["state"], "not_scanned")
        self.assertEqual(sc(self.init.replace(hour=8), init=None)["state"], "not_scanned")
        self.assertEqual(sc(None)["state"], "unknown")
        self.assertEqual(sc(self.init, readable=False)["state"], "unknown")


class StartTimeTests(unittest.TestCase):
    def test_pid_from_registry_and_none_when_absent(self):
        import datetime as dt
        seen = []
        reg = fake_reg({(steam.STEAM_KEY + r"\ActiveProcess", "pid"): 4321})
        t = dt.datetime(2026, 1, 1)
        self.assertEqual(steam.steam_start_time(reg=reg, times=lambda p: seen.append(p) or t), t)
        self.assertEqual(seen, [4321])
        tl = b'"explorer.exe","10","Console","1","1 K"\r\n'
        self.assertIsNone(steam.steam_start_time(run=lambda: tl, reg=fake_reg({}), times=lambda p: t))
        tl = b'"steam.exe","77","Console","1","1 K"\r\n'
        self.assertEqual(steam.steam_start_time(run=lambda: tl, reg=fake_reg({}), times=lambda p: t), t)


if __name__ == "__main__":
    unittest.main()
