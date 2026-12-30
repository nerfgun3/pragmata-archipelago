"""End-to-end bridge tests over a real loopback WebSocket.

A minimal fake Archipelago room (RoomInfo, Connect/Connected or ConnectionRefused, ReceivedItems replay, idempotent
LocationChecks, Sync) is served on 127.0.0.1 and driven by :func:`bridge.protocol.connect_websocket`. The fake is
not a real AP server.

Covers: login handshake, a twice-submitted LocationCheck counted once, reconnect without duplicate state, refusal of
a wrong seed or slot, and refusal of non-loopback URLs.

Run:  python -I -m unittest tests.test_bridge
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.config import validate_loopback_url, ConfigError  # noqa: E402
from tests.support.stub_catalog import StubCatalog  # noqa: E402
from bridge.journal import Journal  # noqa: E402
from bridge.protocol import (  # noqa: E402
    APConnection,
    ConnectionRefusedByServer,
    IdentityMismatch,
    connect_websocket,
)

try:
    import websockets
    from websockets.asyncio.server import serve as ws_serve

    HAVE_WEBSOCKETS = True
except Exception:  # pragma: no cover - env without websockets
    HAVE_WEBSOCKETS = False

CATALOG_VERSION = StubCatalog().catalog_version

SEED = "SEED-LOCAL-1"
SLOT = "Player1"


class FakeAPRoom:
    """A minimal, clearly-mocked AP room served over loopback websockets.

    Tracks ``checked`` location ids as a SET so a twice-submitted LocationCheck
    is naturally idempotent (the real server is idempotent too). Replays a fixed
    received-items list on Sync / at connect (index 0).
    """

    def __init__(self, *, seed=SEED, slot_name=SLOT, received=None) -> None:
        self.seed = seed
        self.slot_name = slot_name
        self.received = received or []  # list[(item, location, player, flags)]
        self.checked: set[int] = set()
        self.connections = 0

    async def handler(self, ws) -> None:
        self.connections += 1
        # 1) RoomInfo first.
        await ws.send(json.dumps([{
            "cmd": "RoomInfo",
            "version": {"major": 0, "minor": 6, "build": 8, "class": "Version"},
            "seed_name": self.seed,
            "games": ["Pragmata Prototype"],
            "password": False,
        }]))
        async for raw in ws:
            for cmd in json.loads(raw):
                name = cmd.get("cmd")
                if name == "Connect":
                    await self._on_connect(ws, cmd)
                elif name == "Sync":
                    await self._send_received(ws, index=0)
                elif name == "LocationChecks":
                    for loc in cmd.get("locations", []):
                        self.checked.add(loc)
                    await ws.send(json.dumps([{
                        "cmd": "RoomUpdate",
                        "checked_locations": sorted(self.checked),
                    }]))

    async def _on_connect(self, ws, cmd) -> None:
        if cmd.get("name") != self.slot_name:
            await ws.send(json.dumps([{"cmd": "ConnectionRefused", "errors": ["InvalidSlot"]}]))
            return
        connected = {
            "cmd": "Connected",
            "team": 0,
            "slot": 1,
            "players": [],
            "missing_locations": [],
            "checked_locations": sorted(self.checked),
            "slot_data": {"schema_version": 1, "game": "Pragmata Prototype", "catalog_version": CATALOG_VERSION},
            "slot_info": {},
            "hint_points": 0,
        }
        # Like the real AP server (_handle_connect), the initial ReceivedItems
        # replay (index 0) rides in the SAME frame as Connected.
        frame = [connected]
        if self.received:
            frame.append(self._received_items(index=0))
        await ws.send(json.dumps(frame))

    def _received_items(self, index: int) -> dict:
        # Dict-form NetworkItems, exactly as AP serialises them on the wire.
        return {
            "cmd": "ReceivedItems",
            "index": index,
            "items": [
                {"item": i, "location": loc, "player": p, "flags": f,
                 "class": "NetworkItem"}
                for (i, loc, p, f) in self.received
            ],
        }

    async def _send_received(self, ws, index: int) -> None:
        await ws.send(json.dumps([self._received_items(index=index)]))


@unittest.skipUnless(HAVE_WEBSOCKETS, "websockets not installed")
class TestRealLoopback(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = StubCatalog()

    def _run(self, coro):
        return asyncio.run(coro)

    async def _with_server(self, room: FakeAPRoom, client_coro):
        # Bind to 127.0.0.1 ONLY (loopback). Port 0 -> OS picks a free port.
        async with ws_serve(room.handler, "127.0.0.1", 0) as server:
            sock = next(iter(server.sockets))
            port = sock.getsockname()[1]
            url = f"ws://127.0.0.1:{port}"
            return await client_coro(url)

    def test_real_login_and_receive(self) -> None:
        room = FakeAPRoom(received=[(9900001, 9900101, 1, 0)])

        async def client(url):
            journal = Journal(":memory:")
            try:
                transport, close = await connect_websocket(url)
                conn = APConnection(transport, journal, self.catalog, seed=SEED, slot=SLOT, team=0)
                await conn.run_until_connected()
                await conn.send_sync()
                await conn.pump(max_messages=5)
                await close()
                return journal.receipt_count(), journal.highest_receipt_index()
            finally:
                journal.close()

        count, highest = self._run(self._with_server(room, client))
        self.assertEqual(count, 1)
        self.assertEqual(highest, 0)

    def test_twice_submitted_check_counted_once(self) -> None:
        room = FakeAPRoom()

        async def client(url):
            journal = Journal(":memory:")
            try:
                transport, close = await connect_websocket(url)
                conn = APConnection(transport, journal, self.catalog, seed=SEED, slot=SLOT, team=0)
                await conn.run_until_connected()
                # Submit the same check twice.
                await conn.send_location_checks([9900101])
                await conn.send_location_checks([9900101])
                await conn.pump(max_messages=5)
                await close()
                return sorted(room.checked), journal.confirmed_checks()
            finally:
                journal.close()

        server_checked, confirmed = self._run(self._with_server(room, client))
        # Server deduped to one; our journal has it confirmed exactly once.
        self.assertEqual(server_checked, [9900101])
        self.assertEqual(confirmed, [9900101])

    def test_reconnect_no_duplicate_state(self) -> None:
        room = FakeAPRoom(received=[(9900001, 9900101, 1, 0)])

        async def client(url):
            journal = Journal(":memory:")
            try:
                for _ in range(2):  # connect twice against the same journal
                    transport, close = await connect_websocket(url)
                    conn = APConnection(transport, journal, self.catalog, seed=SEED, slot=SLOT, team=0)
                    await conn.run_until_connected()
                    await conn.send_sync()
                    await conn.pump(max_messages=5)
                    await close()
                return journal.receipt_count()
            finally:
                journal.close()

        count = self._run(self._with_server(room, client))
        # Two full replays of index 0 -> still exactly one receipt (dedup by index).
        self.assertEqual(count, 1)

    def test_wrong_seed_refused(self) -> None:
        room = FakeAPRoom(seed="DIFFERENT-SEED")

        async def client(url):
            journal = Journal(":memory:")
            try:
                transport, close = await connect_websocket(url)
                conn = APConnection(transport, journal, self.catalog, seed=SEED, slot=SLOT, team=0)
                try:
                    await conn.run_until_connected()
                    return "no-raise"
                except IdentityMismatch:
                    return "identity-mismatch"
                finally:
                    await close()
            finally:
                journal.close()

        self.assertEqual(self._run(self._with_server(room, client)), "identity-mismatch")

    def test_wrong_slot_refused(self) -> None:
        room = FakeAPRoom(slot_name="SomeoneElse")

        async def client(url):
            journal = Journal(":memory:")
            try:
                transport, close = await connect_websocket(url)
                conn = APConnection(transport, journal, self.catalog, seed=SEED, slot=SLOT, team=0)
                try:
                    await conn.run_until_connected()
                    return "no-raise"
                except ConnectionRefusedByServer:
                    return "refused"
                finally:
                    await close()
            finally:
                journal.close()

        self.assertEqual(self._run(self._with_server(room, client)), "refused")


class TestLoopbackGuard(unittest.TestCase):
    """The client must refuse to even OPEN a non-loopback URL."""

    def test_connect_websocket_refuses_non_loopback(self) -> None:
        async def go():
            await connect_websocket("ws://8.8.8.8:38281")

        with self.assertRaises(Exception) as ctx:
            asyncio.run(go())
        # It is a ConfigError (ValueError subclass) raised before any socket.
        self.assertIsInstance(ctx.exception, ValueError)

    def test_validate_loopback_variants(self) -> None:
        for ok in ("ws://127.0.0.1:1", "wss://localhost:2/x", "ws://[::1]:3"):
            self.assertEqual(validate_loopback_url(ok), ok)
        for bad in ("ws://8.8.8.8:1", "ws://0.0.0.0:1", "http://127.0.0.1:1", "ws://example.com:1"):
            with self.assertRaises(ConfigError):
                validate_loopback_url(bad)


if __name__ == "__main__":
    unittest.main()
