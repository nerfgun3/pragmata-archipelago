"""bridge/tls.py: wss:// certificates are checked against certifi's bundle, never the Windows store (0.1.2)."""
import asyncio
import ssl
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import certifi  # noqa: E402
from bridge import tls  # noqa: E402
from launcher import roominfo as R  # noqa: E402


def certifi_count() -> int:
    return certifi.contents().count("-----BEGIN CERTIFICATE-----")


class TestContext(unittest.TestCase):
    def test_certifi_only(self):
        ctx = tls.client_context()
        self.assertEqual(tls.source(), "certifi")
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        # certifi's roots only, no Windows store certificates
        self.assertEqual(len(ctx.get_ca_certs()), certifi_count())
        names = {dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()}
        self.assertTrue({"ISRG Root X1", "ISRG Root X2"} <= names)

    def test_built_once(self):
        self.assertIs(tls.client_context(), tls.client_context())

    def test_ssl_for(self):
        self.assertIs(tls.ssl_for("wss://archipelago.gg:38281"), tls.client_context())
        self.assertIs(tls.ssl_for("WSS://archipelago.gg:38281"), tls.client_context())
        self.assertIsNone(tls.ssl_for("ws://127.0.0.1:38281"))

    def test_without_certifi_falls_back_to_system(self):
        tls._context.cache_clear()
        try:
            with mock.patch.dict(sys.modules, {"certifi": None}):
                self.assertEqual(tls.source(), "system")
                self.assertEqual(tls.client_context().verify_mode, ssl.CERT_REQUIRED)
        finally:
            tls._context.cache_clear()
        self.assertEqual(tls.source(), "certifi")


class FakeConnect:
    def __init__(self, exc=None):
        self.kwargs = None
        self.exc = exc

    def __call__(self, url, **kwargs):
        self.url, self.kwargs = url, kwargs
        raise self.exc or ConnectionRefusedError()


class TestCallers(unittest.TestCase):
    def test_roominfo_passes_context_for_wss(self):
        fake = FakeConnect()
        with mock.patch("websockets.connect", fake):
            with self.assertRaises(R.RoomUnavailable):
                asyncio.run(R.afetch_room_info("archipelago.gg", 38281, timeout=1))
        self.assertEqual(fake.url, "wss://archipelago.gg:38281")
        self.assertIs(fake.kwargs["ssl"], tls.client_context())

    def test_roominfo_no_context_for_loopback(self):
        fake = FakeConnect()
        with mock.patch("websockets.connect", fake):
            with self.assertRaises(R.RoomUnavailable):
                asyncio.run(R.afetch_room_info("127.0.0.1", 38281, timeout=1))
        self.assertIsNone(fake.kwargs["ssl"])

    def test_roominfo_certificate_message(self):
        e = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        e.verify_message = "certificate has expired"
        with mock.patch("websockets.connect", FakeConnect(e)):
            with self.assertRaises(R.RoomUnavailable) as cm:
                asyncio.run(R.afetch_room_info("archipelago.gg", 38281, timeout=1))
        self.assertIn("certificate could not be checked (certificate has expired)", str(cm.exception))

    def test_runner_passes_context_for_wss(self):
        from bridge import protocol
        fake = FakeConnect()
        with mock.patch("websockets.connect", fake):
            with self.assertRaises(ConnectionRefusedError):
                asyncio.run(protocol.connect_websocket("wss://archipelago.gg:38281", open_timeout=1))
        self.assertIs(fake.kwargs["ssl"], tls.client_context())


if __name__ == "__main__":
    unittest.main()
