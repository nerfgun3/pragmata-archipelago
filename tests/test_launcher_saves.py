import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from launcher import saves  # noqa: E402

NOW = 2_000_000_000.0
REAL = {"data000.bin": b"real-zero" * 50, "data001Slot.bin": b"real-one", "SystemData.bin": b"S" * 1000}


class FakeProbes:
    def __init__(self):
        self.procs = []
        self.app = 0
        self.cloud = True
        self.raise_on = None

    def _chk(self, n):
        if self.raise_on == n:
            raise RuntimeError("probe broke")

    def game_processes(self):
        self._chk("procs")
        return self.procs

    def running_app_id(self):
        self._chk("app")
        return self.app

    def cloud_confirmed(self, pid):
        self._chk("cloud")
        return self.cloud


def write_set(folder, files, age=1000):
    folder.mkdir(parents=True, exist_ok=True)
    for n, b in files.items():
        p = folder / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
        os.utime(p, (NOW - age, NOW - age))


def read_set(folder):
    return {e.name: Path(e.path).read_bytes() for e in os.scandir(folder)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="saves_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app = self.tmp / "userdata" / "3357650"
        self.home = self.tmp / "home"
        self.probes = FakeProbes()
        self.live = self.app / "remote" / "win64_save"
        self.real = dict(REAL)

    def mgr(self):
        return saves.SaveManager(self.app, self.home, self.probes, clock=lambda: NOW)

    def make_real(self, files=None):
        write_set(self.live, files if files is not None else self.real)

    def lib(self, m, pid="p1", files=None):
        if files is None:
            tpl = self.tmp / "tpl"
            write_set(tpl, {"data000.bin": b"AP-zero", "data001Slot.bin": b"AP-one" * 9})
            files = tpl
        return m.init_library(pid, str(files))

    def all_gens(self, m, pid="p1"):
        return [read_set(m.gen_dir(pid, g)) for g in m.list_gens(pid)]


class TestLibrary(Base):
    def test_snapshot_dir_stores_verified_generations(self):
        m = self.mgr()
        src = self.tmp / "ap"
        write_set(src, {"data000.bin": b"AP-zero", "data001Slot.bin": b"AP-one"})
        self.assertEqual(m.snapshot_dir("p1", src), 0)
        write_set(src, {"data000.bin": b"AP-zero-2"})
        self.assertEqual(m.snapshot_dir("p1", src), 1)
        self.assertEqual(m.list_gens("p1"), [0, 1])
        self.assertEqual(m.latest_gen("p1"), 1)
        for g in m.list_gens("p1"):
            m.verify_gen("p1", g)
        self.assertEqual(read_set(m.gen_dir("p1", 1)).pop("data000.bin"), b"AP-zero-2")
        self.assertEqual(m.status(), {"gens": {"p1": [0, 1]}})

    def test_init_library_refuses_a_second_time(self):
        m = self.mgr()
        self.lib(m)
        with self.assertRaises(saves.SwapRefused):
            self.lib(m)

    def test_corrupt_generation_fails_verify(self):
        m = self.mgr()
        self.lib(m)
        (m.gen_dir("p1", 0) / "data000.bin").write_bytes(b"changed")
        with self.assertRaises(saves.VerifyFailed):
            m.verify_gen("p1", 0)

    def test_status_without_profiles(self):
        self.assertEqual(self.mgr().status(), {"gens": {}})


class TestLock(Base):
    def setUp(self):
        super().setUp()
        self.make_real()

    def test_lock_held_refuses_everything(self):  # item 1
        m = self.mgr()
        self.lib(m)
        self.home.mkdir(exist_ok=True)
        (self.home / "saves.lock").write_text('{"pid": %d, "t": 0}' % os.getpid())
        m2 = saves.SaveManager(self.app, self.home, self.probes, clock=lambda: NOW,
                               pid_alive=lambda pid: True)
        for fn in (lambda: m2.snapshot_dir("p1", self.live), lambda: m2.init_library("q", "empty")):
            with self.assertRaises(saves.SwapRefused) as cm:
                fn()
            self.assertIn("another launcher operation is running", str(cm.exception))
        self.assertEqual(read_set(self.live), self.real)

    def test_stale_lock_is_broken_and_released(self):  # item 1
        m = self.mgr()
        self.lib(m)
        (self.home / "saves.lock").write_text('{"pid": 99999999, "t": 0}')
        m2 = saves.SaveManager(self.app, self.home, self.probes, clock=lambda: NOW,
                               pid_alive=lambda pid: False)
        m2.snapshot_dir("p1", self.live)
        self.assertFalse((self.home / "saves.lock").exists())

    def test_lock_released_after_crash(self):  # item 1
        m = self.mgr()
        self.lib(m)
        with mock.patch.object(m, "_store_gen", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                m.snapshot_dir("p1", self.live)
        self.assertFalse((self.home / "saves.lock").exists())

    def test_default_pid_alive(self):  # item 1
        self.assertTrue(saves._pid_alive(os.getpid()))
        self.assertFalse(saves._pid_alive(99999999))

    def test_unreadable_lock_stays_closed(self):  # item 1
        m = self.mgr()
        self.lib(m)
        (self.home / "saves.lock").write_text("garbage")
        with self.assertRaises(saves.SwapRefused):
            m.snapshot_dir("p1", self.live)


if __name__ == "__main__":
    unittest.main()
