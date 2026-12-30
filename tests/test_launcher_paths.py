import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from launcher import paths  # noqa: E402


class PathsTests(unittest.TestCase):
    def test_repo_root_is_this_checkout_and_dev(self):
        self.assertEqual(paths.repo_root(), REPO)
        self.assertFalse(paths.is_release())

    def test_dev_resolution(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            self.assertFalse(paths.is_release(r))
            self.assertEqual(paths.sessions_root(r, home="H"), r / "runtime" / "v3-sessions")
            self.assertEqual(paths.sessions_arg(r, "H"), "runtime/v3-sessions")
            self.assertEqual(paths.python_exe(r), r / ".venv" / "Scripts" / "python.exe")
            self.assertEqual(paths.python_exe(r, windowless=True), r / ".venv" / "Scripts" / "pythonw.exe")

    def test_release_resolution(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as h:
            r = Path(d)
            (r / "release.json").write_text("{}")
            (r / "python").mkdir()
            (r / "python" / "python.exe").write_text("x")
            (r / "third_party" / "reframework").mkdir(parents=True)
            (r / "third_party" / "reframework" / "dinput8.dll").write_text("x")
            self.assertTrue(paths.is_release(r))
            self.assertEqual(paths.sessions_root(r, h), Path(h) / "runs" / "v3-sessions")
            self.assertEqual(paths.sessions_arg(r, h), (Path(h) / "runs" / "v3-sessions").as_posix())
            self.assertEqual(paths.python_exe(r), r / "python" / "python.exe")
            self.assertEqual(paths.python_exe(r, windowless=True), r / "python" / "pythonw.exe")

    def test_release_default_home_uses_localappdata(self):
        import os
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as la:
            r = Path(d)
            (r / "release.json").write_text("{}")
            (r / "python").mkdir()
            (r / "python" / "python.exe").write_text("x")
            (r / "third_party" / "reframework").mkdir(parents=True)
            (r / "third_party" / "reframework" / "dinput8.dll").write_text("x")
            old = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = la
            try:
                self.assertEqual(paths.sessions_root(d), Path(la) / "PragmataAP" / "runs" / "v3-sessions")
            finally:
                if old is None:
                    del os.environ["LOCALAPPDATA"]
                else:
                    os.environ["LOCALAPPDATA"] = old


if __name__ == "__main__":
    unittest.main()
