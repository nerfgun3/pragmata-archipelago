import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import config as bridge_config  # noqa: E402
from launcher import profiles as P  # noqa: E402


def make(**kw):
    base = dict(id="main", label="Main", slot="PragmataV3", seed_name="AP_123.x-y", host="archipelago.gg",
                port=38281, yaml_name="PragmataV3.yaml", save_source="gen-0001", created_utc="2026-12-16T00:00:00Z",
                notes="hi")
    base.update(kw)
    return P.Profile(**base)


class Store(unittest.TestCase):
    def test_roundtrip_and_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            P.save_profile(tmp, make())
            P.save_profile(tmp, make(id="a", host="localhost", port=40000))
            self.assertEqual(load := P.load_profile(tmp, "main"), make())
            self.assertEqual([p.id for p in P.list_profiles(tmp)], ["a", "main"])
            self.assertFalse(list((Path(tmp) / "profiles" / "main").glob("*.tmp")))
            self.assertEqual(load.port, 38281)

    def test_no_password_field(self):
        self.assertNotIn("password", {f for f in P._FIELDS})
        with self.assertRaises(TypeError):
            make(password="x")
        with tempfile.TemporaryDirectory() as tmp:
            P.save_profile(tmp, make())
            f = Path(tmp) / "profiles" / "main" / "profile.json"
            data = json.loads(f.read_text())
            data["password"] = "secret"
            f.write_text(json.dumps(data))
            with self.assertRaises(P.ProfileError):
                P.load_profile(tmp, "main")
            self.assertEqual(P.list_profiles(tmp), [])

    def test_validation(self):
        for kw in (dict(id="../x"), dict(id=".."), dict(id=""), dict(slot="Archipelago"), dict(slot="x" * 17), dict(slot="a\tb"),
                   dict(seed_name="bad seed"), dict(host="example.com"), dict(host="192.168.1.2"),
                   dict(port=0), dict(port=70000), dict(port="1"), dict(label=" ")):
            with self.assertRaises(P.ProfileError, msg=kw):
                with tempfile.TemporaryDirectory() as tmp:
                    P.save_profile(tmp, make(**kw))

    def test_folder_mismatch_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            P.save_profile(tmp, make())
            d = Path(tmp) / "profiles"
            (d / "other").mkdir()
            (d / "other" / "profile.json").write_text((d / "main" / "profile.json").read_text())
            (d / "bad").mkdir()
            (d / "bad" / "profile.json").write_text("{")
            with self.assertRaises(P.ProfileError):
                P.load_profile(tmp, "other")
            self.assertEqual([p.id for p in P.list_profiles(tmp)], ["main"])


class Address(unittest.TestCase):
    def test_hosts_match_bridge(self):
        self.assertEqual(P.REMOTE_HOSTS, bridge_config.REMOTE_HOSTS)
        self.assertEqual(P.ALLOWED_HOSTS, tuple(bridge_config.REMOTE_HOSTS) + ("localhost", "127.0.0.1"))

    def test_plain(self):
        self.assertEqual(P.parse_address("archipelago.gg:38281"), ("archipelago.gg", 38281, None, None))
        self.assertEqual(P.parse_address(" localhost:5 "), ("localhost", 5, None, None))
        self.assertEqual(P.parse_address("127.0.0.1:38281"), ("127.0.0.1", 38281, None, None))
        self.assertEqual(P.parse_address("Archipelago.GG")[:2], ("archipelago.gg", 38281))

    def test_link(self):
        self.assertEqual(P.parse_address("archipelago://Slot%201:p%40ss@archipelago.gg:12345"),
                         ("archipelago.gg", 12345, "Slot 1", "p@ss"))
        self.assertEqual(P.parse_address("archipelago://Slot@localhost:38281"), ("localhost", 38281, "Slot", None))
        self.assertEqual(P.parse_address("archipelago://archipelago.gg:1"), ("archipelago.gg", 1, None, None))

    def test_refused(self):
        for bad in ("", "example.com:38281", "ws://localhost:1", "https://archipelago.gg:1", "localhost:99999",
                    "localhost:abc", "archipelago.gg:0", "archipelago.gg/path:1", "archipelago://x:y@evil.com:1",
                    "archipelago.gg.evil.com:1", "a b:1", "archipelago.gg:1?x=1", ":38281", None):
            with self.assertRaises(P.ProfileError, msg=bad):
                P.parse_address(bad)


if __name__ == "__main__":
    unittest.main()
