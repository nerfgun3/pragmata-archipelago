"""Tests for :mod:`bridge.protocol` using an in-memory fake transport.

A :class:`FakeTransport` feeds scripted AP frames to :class:`APConnection` and records what the client sends back:
handshake, identity validation, ReceivedItems journaling (replay, gaps, conflict, quarantine) and the synthetic-check
path, without a network.

Run:  python -I -m unittest tests.test_protocol -v
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.stub_catalog import StubCatalog  # noqa: E402
from bridge.journal import Identity, Journal  # noqa: E402
from bridge.protocol import (  # noqa: E402
    AP_PROTOCOL_VERSION,
    APConnection,
    ConnectionRefusedByServer,
    IdentityMismatch,
    NetworkItem,
    ProtocolError,
    SlotDataSchemaError,
)

AP_ITEM = 9900001
AP_LOC = 9900101


class FakeTransport:
    """A scripted async transport.

    ``incoming`` is a list of frames (each a JSON string) the server "sends".
    ``recv`` pops from the front; when empty it raises EOFError (clean close).
    ``sent`` collects decoded command lists the client transmitted.
    """

    def __init__(self, incoming: list[str]) -> None:
        self._incoming = list(incoming)
        self.sent: list[list[dict]] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        if not self._incoming:
            raise EOFError("no more frames")
        return self._incoming.pop(0)

    async def close(self) -> None:
        self.closed = True

    def feed(self, frame: str) -> None:
        self._incoming.append(frame)


def _frame(*commands: dict) -> str:
    return json.dumps(list(commands))


def _room_info(seed: str = "SEED123", games=("Pragmata Prototype",)) -> dict:
    return {
        "cmd": "RoomInfo",
        "seed_name": seed,
        "games": list(games),
        "version": {"major": 0, "minor": 6, "build": 8, "class": "Version"},
    }


def _connected(team: int = 0, slot: int = 1, slot_data=None) -> dict:
    return {
        "cmd": "Connected",
        "team": team,
        "slot": slot,
        "players": [],
        "missing_locations": [],
        "checked_locations": [],
        "slot_data": slot_data if slot_data is not None else {},
    }


class ProtocolTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.journal = Journal(os.path.join(self._dir.name, "j.sqlite3"))
        self.journal.bind_identity(
            Identity(schema_version=1, game="Pragmata Prototype",
                     seed="SEED123", team=0, slot="Player1")
        )
        self.catalog = StubCatalog()

    def tearDown(self) -> None:
        self.journal.close()
        self._dir.cleanup()

    def _conn(self, transport) -> APConnection:
        return APConnection(
            transport, self.journal, self.catalog,
            seed="SEED123", slot="Player1", team=0,
        )

    def _run(self, coro):
        return asyncio.run(coro)


class TestHandshake(ProtocolTestBase):
    def test_connect_packet_shape(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(_connected())])
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        # Exactly one Connect was sent with the required fields.
        self.assertEqual(len(t.sent), 1)
        connect = t.sent[0][0]
        self.assertEqual(connect["cmd"], "Connect")
        self.assertEqual(connect["game"], "Pragmata Prototype")
        self.assertEqual(connect["name"], "Player1")
        major, minor, build = AP_PROTOCOL_VERSION
        self.assertEqual(connect["version"]["major"], major)
        self.assertEqual(connect["version"]["class"], "Version")
        self.assertEqual(connect["tags"], ["AP"])
        self.assertTrue(connect["slot_data"])
        # items_handling has the remote bit set.
        self.assertTrue(connect["items_handling"] & 0b001)

    def test_seed_mismatch_refused(self) -> None:
        t = FakeTransport([_frame(_room_info(seed="WRONG"))])
        conn = self._conn(t)
        with self.assertRaises(IdentityMismatch):
            self._run(conn.run_until_connected())

    def test_game_not_hosted_refused(self) -> None:
        t = FakeTransport([_frame(_room_info(games=("Some Other Game",)))])
        conn = self._conn(t)
        with self.assertRaises(IdentityMismatch):
            self._run(conn.run_until_connected())

    def test_team_mismatch_refused(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(_connected(team=3))])
        conn = self._conn(t)
        with self.assertRaises(IdentityMismatch):
            self._run(conn.run_until_connected())

    def test_connection_refused_raises(self) -> None:
        refused = {"cmd": "ConnectionRefused", "errors": ["InvalidSlot"]}
        t = FakeTransport([_frame(_room_info()), _frame(refused)])
        conn = self._conn(t)
        with self.assertRaises(ConnectionRefusedByServer) as ctx:
            self._run(conn.run_until_connected())
        self.assertIn("InvalidSlot", ctx.exception.errors)

    def test_frame_before_room_info_is_error(self) -> None:
        t = FakeTransport([_frame(_connected())])  # Connected before RoomInfo
        conn = self._conn(t)
        with self.assertRaises(ProtocolError):
            self._run(conn.run_until_connected())


class TestSlotData(ProtocolTestBase):
    def test_slot_data_catalog_version_mismatch_refused(self) -> None:
        bad = {"game": "Pragmata Prototype", "catalog_version": 999}
        t = FakeTransport([_frame(_room_info()), _frame(_connected(slot_data=bad))])
        conn = self._conn(t)
        with self.assertRaises(SlotDataSchemaError):
            self._run(conn.run_until_connected())

    def test_slot_data_matching_catalog_version_ok(self) -> None:
        good = {"game": "Pragmata Prototype",
                "catalog_version": self.catalog.catalog_version}
        t = FakeTransport([_frame(_room_info()), _frame(_connected(slot_data=good))])
        conn = self._conn(t)
        self._run(conn.run_until_connected())  # no raise

    def test_slot_data_absent_tolerated(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame({"cmd": "Connected",
                          "team": 0, "slot": 1, "players": [],
                          "missing_locations": [], "checked_locations": []})])
        conn = self._conn(t)
        self._run(conn.run_until_connected())  # slot_data missing -> tolerated


class TestSlotValidatorHook(ProtocolTestBase):
    """Opt-in hook (v3 mode); the default None path is covered by every other test."""

    RECV = {"cmd": "ReceivedItems", "index": 0, "items": [[AP_ITEM, AP_LOC, 1, 0]]}

    def _with(self, validator, *frames):
        t = FakeTransport([_frame(_room_info()), _frame(_connected(), self.RECV), *frames])
        return APConnection(t, self.journal, self.catalog, seed="SEED123", slot="Player1",
                            team=0, slot_validator=validator)

    def test_refusal_journals_nothing_in_same_or_later_frames(self) -> None:
        def refuse(_sd):
            raise ValueError("wrong slot")
        conn = self._with(refuse, _frame(self.RECV))
        with self.assertRaises(ValueError):
            self._run(conn.run_until_connected())
        self.assertEqual(self._run(conn.pump(idle_timeout=None)), 0)
        self.assertEqual(self.journal.receipt_count(), 0)
        self.assertIsNone(conn.connected_info)

    def test_acceptance_exposes_result_then_journals(self) -> None:
        conn = self._with(lambda sd: ("ok", sd))
        self._run(conn.run_until_connected())
        self.assertEqual(conn.slot_agreement, ("ok", {}))
        self.assertEqual(self.journal.receipt_count(), 1)

    def test_pump_before_acceptance_refused(self) -> None:
        conn = self._with(lambda sd: sd)
        conn._t = FakeTransport([_frame(self.RECV)])  # skip the handshake entirely
        with self.assertRaises(ProtocolError):
            self._run(conn.pump(idle_timeout=None))
        self.assertEqual(self.journal.receipt_count(), 0)


class TestReceivedItems(ProtocolTestBase):
    def _connect(self, t) -> APConnection:
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        return conn

    def test_received_items_journaled(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": 0,
                "items": [[AP_ITEM, AP_LOC, 1, 0]]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertEqual(self.journal.highest_receipt_index(), 0)

    def test_duplicate_item_distinct_indices(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": 0,
                "items": [[AP_ITEM, AP_LOC, 1, 0], [AP_ITEM, 9900102, 1, 0]]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertEqual(self.journal.receipt_count(), 2)

    def test_index0_replay_idempotent(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": 0, "items": [[AP_ITEM, AP_LOC, 1, 0]]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv), _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=2))
        self.assertEqual(self.journal.receipt_count(), 1)

    def test_unknown_item_quarantined(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": 0,
                "items": [[99999999, AP_LOC, 1, 0]]}  # not in catalog
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        # Still journaled (index consistency) but quarantined for review.
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertEqual(self.journal.quarantine_count(), 1)
        self.assertEqual(
            self.journal.quarantine_entries()[0]["kind"], "unknown_item_id"
        )

    def test_conflicting_receipt_fails_closed(self) -> None:
        first = {"cmd": "ReceivedItems", "index": 0, "items": [[AP_ITEM, AP_LOC, 1, 0]]}
        # Same index 0 but a different item -> ReceiptConflict propagates.
        conflict = {"cmd": "ReceivedItems", "index": 0, "items": [[AP_ITEM, 9900109, 1, 0]]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(first), _frame(conflict)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))  # record first
        from bridge.journal import ReceiptConflict
        with self.assertRaises(ReceiptConflict):
            self._run(conn.pump(max_messages=1))  # conflict

    def test_bad_index_ignored(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": -5, "items": [[AP_ITEM, AP_LOC, 1, 0]]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()), _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertEqual(self.journal.receipt_count(), 0)

    def test_room_update_confirms_checks(self) -> None:
        upd = {"cmd": "RoomUpdate", "checked_locations": [AP_LOC]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()), _frame(upd)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertIn(AP_LOC, self.journal.confirmed_checks())


class TestExplicitWrites(ProtocolTestBase):
    def test_synthetic_check_sends_known_location(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(_connected())])
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        self._run(conn.send_location_checks([AP_LOC]))
        # The LocationChecks frame was sent and the check is pending.
        last = t.sent[-1][0]
        self.assertEqual(last["cmd"], "LocationChecks")
        self.assertEqual(last["locations"], [AP_LOC])
        self.assertIn(AP_LOC, self.journal.pending_checks())

    def test_synthetic_check_refuses_unknown_location(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(_connected())])
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        before = len(t.sent)
        self._run(conn.send_location_checks([424242]))  # unknown
        # Nothing sent; nothing pending.
        self.assertEqual(len(t.sent), before)
        self.assertEqual(self.journal.pending_checks(), [])

    def test_sync_sends_sync(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(_connected())])
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        self._run(conn.send_sync())
        self.assertEqual(t.sent[-1][0]["cmd"], "Sync")


class TestNetworkItem(unittest.TestCase):
    def test_from_list_full(self) -> None:
        ni = NetworkItem.from_list([1, 2, 3, 4])
        self.assertEqual((ni.item, ni.location, ni.player, ni.flags), (1, 2, 3, 4))

    def test_from_list_missing_flags_defaults_zero(self) -> None:
        ni = NetworkItem.from_list([1, 2, 3])
        self.assertEqual(ni.flags, 0)

    def test_from_list_rejects_short(self) -> None:
        with self.assertRaises(ProtocolError):
            NetworkItem.from_list([1, 2])

    # --- real AP dict-form NetworkItem (the shape json.loads actually yields) --

    def test_from_wire_dict_full(self) -> None:
        # Exactly what AP's _scan_for_TypedTuples emits for a NetworkItem.
        raw = {"item": 9900001, "location": 9900101, "player": 1, "flags": 0,
               "class": "NetworkItem"}
        ni = NetworkItem.from_wire(raw)
        self.assertEqual((ni.item, ni.location, ni.player, ni.flags),
                         (9900001, 9900101, 1, 0))

    def test_from_wire_dict_extra_keys_ignored(self) -> None:
        raw = {"item": 1, "location": 2, "player": 3, "flags": 5, "class": "X",
               "unexpected": "ignored"}
        ni = NetworkItem.from_wire(raw)
        self.assertEqual(ni.flags, 5)

    def test_from_wire_dict_missing_flags_rejected(self) -> None:
        # No guessed defaults for the dict form: every field is required.
        with self.assertRaises(ProtocolError):
            NetworkItem.from_wire({"item": 1, "location": 2, "player": 3})

    def test_from_wire_dict_missing_item_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            NetworkItem.from_wire({"location": 2, "player": 3, "flags": 0})

    def test_from_wire_dict_non_int_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            NetworkItem.from_wire(
                {"item": "x", "location": 2, "player": 3, "flags": 0}
            )

    def test_from_wire_dict_bool_rejected(self) -> None:
        # bool is a subclass of int; AP ids are never bools.
        with self.assertRaises(ProtocolError):
            NetworkItem.from_wire(
                {"item": True, "location": 2, "player": 3, "flags": 0}
            )

    def test_from_list_alias_matches_from_wire(self) -> None:
        self.assertEqual(NetworkItem.from_list([1, 2, 3, 4]),
                         NetworkItem.from_wire([1, 2, 3, 4]))


def _net_item(item: int = AP_ITEM, location: int = AP_LOC, player: int = 1,
              flags: int = 0) -> dict:
    """Build a realistic AP dict-form NetworkItem (post-json.loads shape)."""
    return {"item": item, "location": location, "player": player,
            "flags": flags, "class": "NetworkItem"}


class TestRealisticWire(ProtocolTestBase):
    """Regressions for the two real-wire bugs found in the parent AP 0.6.8 run.

    Bug 1: dict-form NetworkItems were rejected, dropping every received item.
    Bug 2: a ReceivedItems riding in the SAME frame as Connected was dropped
    because _await_connected returned before dispatching the frame remainder.
    """

    def _connect(self, t) -> APConnection:
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        return conn

    def test_received_items_dict_form_journaled(self) -> None:
        # Separate frame, but dict-form items as the real server sends them.
        recv = {"cmd": "ReceivedItems", "index": 0, "items": [_net_item()]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertEqual(self.journal.highest_receipt_index(), 0)

    def test_connected_and_received_items_same_frame(self) -> None:
        # The exact AP shape: [Connected, ReceivedItems] in ONE frame. The
        # own-world item must be journalled during run_until_connected, with no
        # separate ReceivedItems frame following.
        recv = {"cmd": "ReceivedItems", "index": 0, "items": [_net_item()]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected(), recv)])
        conn = self._connect(t)
        self.assertEqual(self.journal.receipt_count(), 1,
                         "own-world item in the Connected frame was dropped")
        self.assertEqual(self.journal.highest_receipt_index(), 0)

    def test_synthetic_check_then_received_item_same_run(self) -> None:
        # Models the parent's flow: connect (no history yet), send the check,
        # then the server echoes the own-world item back as dict-form.
        recv = {"cmd": "ReceivedItems", "index": 0, "items": [_net_item()]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected())])
        conn = self._connect(t)
        self.assertEqual(self.journal.receipt_count(), 0)
        self._run(conn.send_location_checks([AP_LOC]))
        t.feed(_frame({"cmd": "RoomUpdate", "checked_locations": [AP_LOC]}))
        t.feed(_frame(recv))
        self._run(conn.pump(max_messages=5))
        self.assertIn(AP_LOC, self.journal.confirmed_checks())
        self.assertEqual(self.journal.receipt_count(), 1)

    def test_reconnect_replay_same_frame_idempotent(self) -> None:
        # First session: item arrives in the Connected frame.
        recv = {"cmd": "ReceivedItems", "index": 0, "items": [_net_item()]}
        t1 = FakeTransport([_frame(_room_info()), _frame(_connected(), recv)])
        self._connect(t1)
        self.assertEqual(self.journal.receipt_count(), 1)
        # Reconnect (same journal): the server replays index 0 in the Connected
        # frame again. It must be recognised as identical, not double-counted.
        t2 = FakeTransport([_frame(_room_info()), _frame(_connected(), recv)])
        self._connect(t2)
        self.assertEqual(self.journal.receipt_count(), 1)

    def test_unknown_item_dict_form_quarantined(self) -> None:
        recv = {"cmd": "ReceivedItems", "index": 0,
                "items": [_net_item(item=99999999)]}  # not in catalog
        t = FakeTransport([_frame(_room_info()), _frame(_connected(), recv)])
        conn = self._connect(t)
        # Journalled for index consistency, but quarantined, never acted on.
        self.assertEqual(self.journal.receipt_count(), 1)
        self.assertEqual(self.journal.quarantine_count(), 1)
        self.assertEqual(
            self.journal.quarantine_entries()[0]["kind"], "unknown_item_id"
        )

    def test_malformed_record_in_frame_commits_nothing(self) -> None:
        # One good + one malformed (missing flags) dict item in the same frame.
        # The whole frame is rejected; the journal must stay empty (no partial
        # batch commit).
        recv = {"cmd": "ReceivedItems", "index": 0,
                "items": [_net_item(), {"item": 1, "location": 2, "player": 3}]}
        t = FakeTransport([_frame(_room_info()), _frame(_connected()),
                           _frame(recv)])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        self.assertEqual(self.journal.receipt_count(), 0)


class TestFeedItemSendAndDatapackage(ProtocolTestBase):
    def _connect(self, t) -> APConnection:
        conn = self._conn(t)
        self._run(conn.run_until_connected())
        return conn

    @staticmethod
    def _conn_cmd() -> dict:
        c = _connected(slot=1)
        c["slot_info"] = {"1": {"name": "Player1", "game": "Pragmata Prototype"},
                          "2": {"name": "Friend", "game": "Dark Souls III"}}
        return c

    @staticmethod
    def _send(finder, recv, item=5, loc=7, flags=1) -> dict:
        return {"cmd": "PrintJSON", "type": "ItemSend", "receiving": recv,
                "item": {"item": item, "location": loc, "player": finder, "flags": flags}, "data": []}

    def test_item_send_filter_keeps_only_events_concerning_our_slot(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(self._conn_cmd()),
                           _frame(self._send(1, 2), self._send(2, 1, loc=8), self._send(2, 2, loc=9),
                                  self._send(1, 1, loc=10), {"cmd": "PrintJSON", "type": "Chat", "data": []})])
        conn = self._connect(t)
        self._run(conn.pump(max_messages=1))
        evs = conn.drain_item_sends()
        self.assertEqual([(e["finder"], e["receiver"], e["location"]) for e in evs], [(1, 2, 7), (2, 1, 8), (1, 1, 10)])
        self.assertEqual(evs[0]["flags"], 1)
        self.assertEqual(conn.drain_item_sends(), [])

    def test_datapackage_requested_without_own_game_and_stored(self) -> None:
        dp = {"cmd": "DataPackage", "data": {"games": {"Dark Souls III": {
            "item_name_to_id": {"Estus Shard [x]": 5}, "location_name_to_id": {"FS: Sword": 7}}}}}
        t = FakeTransport([_frame(_room_info(games=("Pragmata Prototype", "Dark Souls III"))),
                           _frame(self._conn_cmd()), _frame(dp)])
        conn = self._connect(t)
        self._run(conn.request_datapackage())
        self.assertEqual(t.sent[-1], [{"cmd": "GetDataPackage", "games": ["Dark Souls III"]}])
        self.assertFalse(conn.datapackage_settled)
        self._run(conn.pump(max_messages=1))
        self.assertTrue(conn.datapackage_settled)
        self.assertEqual(conn.slot_game(2), "Dark Souls III")
        self.assertEqual(conn.lookup_item_name("Dark Souls III", 5), "Estus Shard [x]")
        self.assertEqual(conn.lookup_location_name("Dark Souls III", 7), "FS: Sword")
        self.assertIsNone(conn.lookup_item_name("Dark Souls III", 99))
        t.sent.clear()
        self._run(conn.request_datapackage())          # cached: no second request
        self.assertEqual(t.sent, [])

    def test_datapackage_failure_never_raises(self) -> None:
        t = FakeTransport([_frame(_room_info()), _frame(self._conn_cmd())])
        conn = self._connect(t)

        async def boom(_):
            raise OSError("closed")
        conn.send_commands = boom
        self._run(conn.request_datapackage())
        self.assertTrue(conn.datapackage_settled)


if __name__ == "__main__":
    unittest.main()
