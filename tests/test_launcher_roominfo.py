import asyncio
import json
import sys
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import websockets  # noqa: E402
from launcher import roominfo as R  # noqa: E402

ROOM = {"cmd": "RoomInfo", "version": {"major": 0, "minor": 6, "build": 8, "class": "Version"},
        "generator_version": {"major": 0, "minor": 6, "build": 7, "class": "Version"},
        "seed_name": "SEED-LOCAL.1", "games": ["PRAGMATA", "Archipelago"], "password": True,
        "tags": ["AP"], "datapackage_checksums": {}}


class FakeServer:
    """Loopback websockets server; ``payload`` is sent as the first frame. Records every received frame."""

    def __init__(self, payload):
        self.payload = payload
        self.received = []
        self.port = None
        self._ready = threading.Event()

    async def _handler(self, ws):
        await ws.send(self.payload)
        try:
            async for msg in ws:
                self.received.append(msg)
        except websockets.ConnectionClosed:
            pass

    def _run(self):
        async def main():
            self._stop = asyncio.Event()
            async with websockets.serve(self._handler, "127.0.0.1", 0) as server:
                self.port = server.sockets[0].getsockname()[1]
                self._loop = asyncio.get_running_loop()
                self._ready.set()
                await self._stop.wait()
        asyncio.run(main())

    def __enter__(self):
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *a):
        self._loop.call_soon_threadsafe(self._stop.set)
        self._t.join(5)


class FetchRoomInfo(unittest.TestCase):
    def test_ok_and_no_connect_sent(self):
        with FakeServer(json.dumps([ROOM])) as srv:
            info = R.fetch_room_info("127.0.0.1", srv.port, timeout=3)
        self.assertEqual(info, {"seed_name": "SEED-LOCAL.1", "version": "0.6.8", "generator_version": "0.6.7",
                                "games": ["PRAGMATA", "Archipelago"], "password": True, "tags": ["AP"]})
        self.assertEqual(srv.received, [])

    def test_localhost_name(self):
        with FakeServer(json.dumps([ROOM])) as srv:
            try:
                info = R.fetch_room_info("localhost", srv.port, timeout=3)
            except R.RoomUnavailable:
                self.skipTest("localhost resolves to ::1 only here")
        self.assertEqual(info["seed_name"], "SEED-LOCAL.1")

    def test_bad_data(self):
        bad_seed = dict(ROOM, seed_name="bad seed!")
        for payload in ("not json", json.dumps({"cmd": "RoomInfo"}), json.dumps([{"cmd": "Other"}]),
                        json.dumps([bad_seed]), json.dumps([dict(ROOM, seed_name=5)]), json.dumps([])):
            with FakeServer(payload) as srv:
                with self.assertRaises(R.RoomUnavailable, msg=payload):
                    R.fetch_room_info("127.0.0.1", srv.port, timeout=3)

    def test_refused(self):
        with FakeServer("[]") as srv:
            port = srv.port
        with self.assertRaises(R.RoomUnavailable) as cm:
            R.fetch_room_info("127.0.0.1", port, timeout=3)
        self.assertIn("refused", str(cm.exception))

    def test_timeout(self):
        async def silent(ws):
            await ws.wait_closed()

        result = {}

        def run():
            async def main():
                async with websockets.serve(silent, "127.0.0.1", 0) as s:
                    result["port"] = s.sockets[0].getsockname()[1]
                    result["loop"] = asyncio.get_running_loop()
                    result["stop"] = asyncio.Event()
                    result["ev"].set()
                    await result["stop"].wait()
            asyncio.run(main())

        result["ev"] = threading.Event()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        result["ev"].wait(5)
        try:
            with self.assertRaises(R.RoomUnavailable) as cm:
                R.fetch_room_info("127.0.0.1", result["port"], timeout=0.5)
            self.assertIn("in time", str(cm.exception))
        finally:
            result["loop"].call_soon_threadsafe(result["stop"].set)
            t.join(5)

    def test_not_websocket(self):
        import socketserver

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(1024)
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")

        with socketserver.TCPServer(("127.0.0.1", 0), H) as s:
            t = threading.Thread(target=s.handle_request, daemon=True)
            t.start()
            with self.assertRaises(R.RoomUnavailable):
                R.fetch_room_info("127.0.0.1", s.server_address[1], timeout=3)
            t.join(5)

    def test_host_policy(self):
        for host in ("example.com", "192.168.0.1", "0.0.0.0", ""):
            with self.assertRaises(R.RoomUnavailable):
                R.build_url(host, 38281)
        with self.assertRaises(R.RoomUnavailable):
            R.build_url("127.0.0.1", 0)
        self.assertEqual(R.build_url("archipelago.gg", 38281), "wss://archipelago.gg:38281")
        self.assertEqual(R.build_url("127.0.0.1", 5), "ws://127.0.0.1:5")

    def test_parse_without_versions(self):
        info = R.parse_room_info(json.dumps([{"cmd": "RoomInfo", "seed_name": "S"}]))
        self.assertEqual((info["version"], info["games"], info["password"]), ("", [], False))


if __name__ == "__main__":
    unittest.main()
