"""Async Archipelago (AP) protocol client for the Pragmata bridge.

This implements the subset of the AP network protocol (0.6.8) the bridge needs: connect to a room,
validate identity, journal received items and send location checks. It delivers nothing into the game.

The connection URL is validated before any socket opens. The only method that writes to the server is
:meth:`APConnection.send_location_checks`. A seed, slot, team or slot_data mismatch refuses the session.
Every received item goes to the SQLite journal first.

The transport is injected (``send(str)`` / ``recv() -> str`` / ``close()`` coroutines), so tests use an
in-memory fake instead of a network.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid as uuid_module
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol, Sequence

from . import AP_GAME, SCHEMA_VERSION, __version__
from .catalog import Catalog
from .journal import Journal, ReceiptConflict
from .snapshot_checks import is_strict_int

__all__ = [
    "AP_PROTOCOL_VERSION",
    "ITEMS_HANDLING_REMOTE",
    "ITEMS_HANDLING_OWN_WORLD",
    "ITEMS_HANDLING_STARTING_INVENTORY",
    "ProtocolError",
    "ConnectionRefusedByServer",
    "IdentityMismatch",
    "SlotDataSchemaError",
    "Transport",
    "NetworkItem",
    "APEventSink",
    "APConnection",
]


# The AP protocol version we advertise (Archipelago 0.6.8).
AP_PROTOCOL_VERSION = (0, 6, 8)

# items_handling flag bits (see the AP network protocol).
ITEMS_HANDLING_REMOTE = 0b001  # receive items from other worlds
ITEMS_HANDLING_OWN_WORLD = 0b010  # receive items from own world (needs REMOTE)
ITEMS_HANDLING_STARTING_INVENTORY = 0b100  # receive starting inv (needs REMOTE)


class ProtocolError(RuntimeError):
    """Base class for protocol errors."""


class ConnectionRefusedByServer(ProtocolError):
    """Raised when the server sends ConnectionRefused."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = list(errors)
        super().__init__(f"server refused connection: {self.errors}")


class IdentityMismatch(ProtocolError):
    """Raised when server identity (seed/slot/team) does not match the expected identity."""


class SlotDataSchemaError(ProtocolError):
    """Raised when Connected.slot_data fails schema validation."""


class Transport(Protocol):
    """Minimal async transport interface the protocol depends on."""

    async def send(self, data: str) -> None: ...

    async def recv(self) -> str: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class NetworkItem:
    """An AP NetworkItem (item, location, player, flags)."""

    item: int
    location: int
    player: int
    flags: int

    @classmethod
    def from_wire(cls, raw: Any) -> "NetworkItem":
        """Decode one AP ``NetworkItem`` as it appears after ``json.loads``.

        A real server sends a dict (``item``, ``location``, ``player``, ``flags``, all required true ints;
        ``class`` and extra keys are ignored). A list/tuple ``[item, location, player, flags]`` is also
        accepted, with ``flags`` optional (0). A missing or non-int field raises :class:`ProtocolError`.
        """
        if isinstance(raw, dict):
            for key in ("item", "location", "player", "flags"):
                if key not in raw:
                    raise ProtocolError(
                        f"malformed NetworkItem dict: missing {key!r} in {raw!r}"
                    )
            return cls(
                item=_as_int(raw["item"], "NetworkItem.item"),
                location=_as_int(raw["location"], "NetworkItem.location"),
                player=_as_int(raw["player"], "NetworkItem.player"),
                flags=_as_int(raw["flags"], "NetworkItem.flags"),
            )
        if isinstance(raw, (list, tuple)):
            if len(raw) < 3:
                raise ProtocolError(f"malformed NetworkItem list: {raw!r}")
            item = _as_int(raw[0], "NetworkItem.item")
            location = _as_int(raw[1], "NetworkItem.location")
            player = _as_int(raw[2], "NetworkItem.player")
            flags = _as_int(raw[3], "NetworkItem.flags") if len(raw) > 3 else 0
            return cls(item=item, location=location, player=player, flags=flags)
        raise ProtocolError(f"malformed NetworkItem (not dict or list): {raw!r}")

    # Alias of from_wire.
    @classmethod
    def from_list(cls, raw: Any) -> "NetworkItem":
        return cls.from_wire(raw)


def _as_int(value: Any, what: str) -> int:
    if not is_strict_int(value):
        raise ProtocolError(f"{what} must be an int, got {value!r}")
    return value


@dataclass
class APEventSink:
    """Collects observable events for diagnostics and tests.

    The connection appends human-readable, secret-free events here.
    """

    events: list[str] = field(default_factory=list)

    def emit(self, event: str) -> None:
        self.events.append(event)


class APConnection:
    """Drives one AP session over an injected transport.

    Typical lifecycle::

        conn = APConnection(transport, journal, catalog, seed=..., slot=..., team=0)
        await conn.run_until_connected()   # RoomInfo -> Connect -> Connected
        await conn.pump(max_messages=...)   # process ReceivedItems etc.

    Receiving is read-only. :meth:`send_location_checks` is the only method that writes to the server.
    """

    def __init__(
        self,
        transport: Transport,
        journal: Journal,
        catalog: Catalog,
        *,
        seed: str,
        slot: str,
        team: int = 0,
        password: str | None = None,
        game: str = AP_GAME,
        uuid: str | None = None,
        sink: APEventSink | None = None,
        receipt_item_id: Callable[[int], int] | None = None,
        slot_validator: Callable[[Any], Any] | None = None,
    ) -> None:
        self._t = transport
        # Maps a server item id to the id journalled for its receipt; None journals the server id unchanged.
        self._receipt_item_id = receipt_item_id
        # Called with Connected.slot_data before any journal write. If it raises, the exception propagates,
        # the connection stops and nothing is journalled. Its result is exposed as ``slot_agreement``.
        self._slot_validator = slot_validator
        self._slot_agreement: Any = None
        self._slot_accepted = slot_validator is None
        self._journal = journal
        self._seed = seed
        self._slot = slot
        self._team = team
        self._password = password
        self._catalog = catalog
        self._game = game
        # Non-identifying session uuid; which save is loaded is the journal's concern.
        self._uuid = uuid or f"pragmata-ap-bridge-{uuid_module.uuid4()}"
        self._sink = sink or APEventSink()

        self._room_info: dict[str, Any] | None = None
        self._connected: dict[str, Any] | None = None
        self._slot_id: int | None = None
        self._closed = False
        # Display only. ``datapackage`` maps game -> {"items": {id: name}, "locations": {id: name}}; the
        # runner may replace it with a dict shared across reconnects.
        self.datapackage: dict[str, dict[str, dict[int, str]]] = {}
        self._item_sends: list[dict[str, Any]] = []
        self._dp_requested_at: float | None = None
        self._dp_pending: set[str] = set()
        # Display only: LocationInfo replies to our own LocationScouts, location id -> {"item", "player", "flags"}.
        # The runner may replace it with a dict shared across reconnects.
        self.scout_results: dict[int, dict[str, int]] = {}
        self._scout_sent: set[int] = set()

    # accessors

    @property
    def sink(self) -> APEventSink:
        return self._sink

    @property
    def room_info(self) -> dict[str, Any] | None:
        return self._room_info

    @property
    def connected_info(self) -> dict[str, Any] | None:
        return self._connected

    @property
    def slot_id(self) -> int | None:
        return self._slot_id

    @property
    def player_names(self) -> dict[int, str]:
        """slot -> player alias/name from Connected.players (own team only); empty before Connected."""
        out: dict[int, str] = {}
        players = (self._connected or {}).get("players")
        for pl in players if isinstance(players, list) else ():
            if (isinstance(pl, dict) and isinstance(pl.get("slot"), int)
                    and pl.get("team", self._team) == self._team):
                nm = pl.get("alias") or pl.get("name")
                if isinstance(nm, str) and nm:
                    out[pl["slot"]] = nm
        return out

    def slot_game(self, slot: int) -> str | None:
        """Game of ``slot`` from Connected.slot_info (None when unknown)."""
        info = ((self._connected or {}).get("slot_info") or {})
        ent = info.get(str(slot)) if isinstance(info, dict) else None
        if ent is None and isinstance(info, dict):
            ent = info.get(slot)
        g = ent.get("game") if isinstance(ent, dict) else None
        return g if isinstance(g, str) and g else None

    def lookup_item_name(self, game: str | None, item_id: int) -> str | None:
        return (self.datapackage.get(game or "") or {}).get("items", {}).get(item_id)

    def lookup_location_name(self, game: str | None, location_id: int) -> str | None:
        return (self.datapackage.get(game or "") or {}).get("locations", {}).get(location_id)

    @property
    def datapackage_settled(self) -> bool:
        """True when no DataPackage reply is awaited (none needed, answered, or given up after 15 s)."""
        if not self._dp_pending:
            return True
        return self._dp_requested_at is not None and time.monotonic() - self._dp_requested_at > 15.0

    def drain_item_sends(self) -> list[dict[str, Any]]:
        """ItemSend events that concern our slot (finder or receiver), oldest first; clears the queue."""
        out, self._item_sends = self._item_sends, []
        return out

    async def request_datapackage(self) -> None:
        """Request the name tables of games not yet cached, for feed text only. Best effort, never raises."""
        try:
            info = (self._connected or {}).get("slot_info")
            games = {e.get("game") for s, e in (info.items() if isinstance(info, dict) else ())
                     if isinstance(e, dict) and isinstance(e.get("game"), str)
                     and str(s) != str(self._slot_id)}
            if not games:
                rg = (self._room_info or {}).get("games")
                games = {g for g in rg if isinstance(g, str)} - {self._game} if isinstance(rg, list) else set()
            need = sorted(g for g in games if g not in self.datapackage)
            if not need:
                return
            self._dp_pending = set(need)
            self._dp_requested_at = time.monotonic()
            await self.send_commands([{"cmd": "GetDataPackage", "games": need}])
            self._sink.emit(f"sent GetDataPackage games={need}")
        except Exception as exc:  # noqa: BLE001 - display only
            self._dp_pending = set()
            self._sink.emit(f"GetDataPackage failed: {type(exc).__name__}")

    async def scout_locations(self, location_ids: Any, create_as_hint: int = 0) -> int:
        """Send one LocationScouts for ``location_ids`` (this slot's ids only; the server raises KeyError otherwise).

        ``create_as_hint`` 0 = silent, 2 = hint (announces only new hints). Returns the number requested; never
        raises. Replies land in ``scout_results``.
        """
        try:
            ids = sorted({i for i in location_ids if is_strict_int(i)})
            if not ids or create_as_hint not in (0, 1, 2):
                return 0
            self._scout_sent = set(ids)
            await self.send_commands(
                [{"cmd": "LocationScouts", "locations": ids, "create_as_hint": int(create_as_hint)}]
            )
            self._sink.emit(f"sent LocationScouts locations={len(ids)} create_as_hint={create_as_hint}")
            return len(ids)
        except Exception as exc:  # noqa: BLE001 - display only
            self._sink.emit(f"LocationScouts failed: {type(exc).__name__}")
            return 0

    @property
    def slot_agreement(self) -> Any:
        """The ``slot_validator`` result (None without a validator or before Connected)."""
        return self._slot_agreement

    # framing

    @staticmethod
    def _decode(raw: str) -> list[dict[str, Any]]:
        """Decode a websocket text frame into a list of AP command dicts."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"invalid JSON frame: {exc}") from exc
        if not isinstance(data, list):
            raise ProtocolError("AP frame must be a JSON array of commands")
        out: list[dict[str, Any]] = []
        for cmd in data:
            if not isinstance(cmd, dict) or "cmd" not in cmd:
                raise ProtocolError(f"malformed AP command: {cmd!r}")
            out.append(cmd)
        return out

    @staticmethod
    def _encode(commands: list[dict[str, Any]]) -> str:
        return json.dumps(commands)

    async def send_commands(self, commands: list[dict[str, Any]]) -> None:
        await self._t.send(self._encode(commands))

    async def _recv(self) -> list[dict[str, Any]]:
        raw = await self._t.recv()
        return self._decode(raw)

    # handshake

    def _build_connect(self) -> dict[str, Any]:
        """Build the Connect packet; items_handling asks for every item category the bridge may replay."""
        items_handling = (
            ITEMS_HANDLING_REMOTE
            | ITEMS_HANDLING_OWN_WORLD
            | ITEMS_HANDLING_STARTING_INVENTORY
        )
        major, minor, build = AP_PROTOCOL_VERSION
        return {
            "cmd": "Connect",
            "game": self._game,
            "name": self._slot,
            "password": self._password,
            "uuid": self._uuid,
            "version": {
                "major": major,
                "minor": minor,
                "build": build,
                "class": "Version",
            },
            "items_handling": items_handling,
            "tags": ["AP"],
            "slot_data": True,
        }

    async def run_until_connected(self) -> dict[str, Any]:
        """Perform the RoomInfo -> Connect -> Connected handshake and return the Connected payload.

        Raises on refusal or on an identity or schema mismatch.
        """
        await self._await_room_info()
        await self.send_commands([self._build_connect()])
        self._sink.emit("sent Connect")
        return await self._await_connected()

    async def _await_room_info(self) -> None:
        for cmd in await self._recv():
            name = cmd.get("cmd")
            if name == "RoomInfo":
                self._room_info = cmd
                self._validate_room_info(cmd)
                self._sink.emit("received RoomInfo")
                return
            raise ProtocolError(f"expected RoomInfo, got {name!r}")
        raise ProtocolError("connection closed before RoomInfo")

    def _validate_room_info(self, info: dict[str, Any]) -> None:
        seed_name = info.get("seed_name")
        if seed_name is not None and seed_name != self._seed:
            raise IdentityMismatch(
                f"room seed {seed_name!r} does not match expected {self._seed!r}"
            )
        games = info.get("games")
        if isinstance(games, list) and games and self._game not in games:
            raise IdentityMismatch(
                f"room does not host game {self._game!r}; hosts {games!r}"
            )

    async def _await_connected(self) -> dict[str, Any]:
        frame = await self._recv()
        for position, cmd in enumerate(frame):
            name = cmd.get("cmd")
            if name == "Connected":
                self._handle_connected(cmd)
                self._sink.emit(
                    f"Connected slot={self._slot_id} team={cmd.get('team')}"
                )
                # The server sends the index-0 ReceivedItems replay in the same frame as Connected; dispatch the
                # rest of the frame now that identity is validated, or those items would never be journalled.
                for trailing in frame[position + 1:]:
                    self._dispatch(trailing)
                return cmd
            if name == "ConnectionRefused":
                errors = cmd.get("errors") or []
                self._sink.emit(f"ConnectionRefused {errors}")
                raise ConnectionRefusedByServer(errors)
            raise ProtocolError(f"expected Connected/ConnectionRefused, got {name!r}")
        raise ProtocolError("connection closed during Connect")

    def _handle_connected(self, cmd: dict[str, Any]) -> None:
        team = cmd.get("team")
        if team != self._team:
            raise IdentityMismatch(
                f"connected team {team!r} does not match expected {self._team!r}"
            )
        self._slot_id = cmd.get("slot")
        self._validate_slot_data(cmd.get("slot_data"))
        if self._slot_validator is not None:
            try:
                self._slot_agreement = self._slot_validator(cmd.get("slot_data"))
            except Exception as exc:
                # Fail closed before the rest of this frame or any later frame can touch the journal.
                self._closed = True
                self._sink.emit(f"slot_validator refused slot_data (fail closed): {exc}")
                raise
            self._slot_accepted = True
            self._sink.emit("slot_validator accepted slot_data")
        self._connected = cmd

        checked = cmd.get("checked_locations") or []
        valid_checked = [c for c in checked if isinstance(c, int)]
        if valid_checked:
            self._journal.sync_confirmed_from_server(valid_checked)

    def _validate_slot_data(self, slot_data: Any) -> None:
        """Validate Connected.slot_data against the catalog schema.

        Absent slot_data and unknown keys are tolerated. ``schema_version`` / ``protocol_version``, ``game`` and
        ``catalog_version``, when present, must match ours; a mismatch is a hard error (world/bridge skew).
        """
        if slot_data is None:
            self._sink.emit("slot_data absent (tolerated)")
            return
        if not isinstance(slot_data, dict):
            raise SlotDataSchemaError("slot_data must be an object")
        for key in ("schema_version", "protocol_version"):
            version = slot_data.get(key)
            if version is not None and version != SCHEMA_VERSION:
                raise SlotDataSchemaError(
                    f"slot_data {key} {version!r} != {SCHEMA_VERSION}"
                )
        game = slot_data.get("game")
        if game is not None and game != self._game:
            raise SlotDataSchemaError(
                f"slot_data game {game!r} != {self._game!r}"
            )
        catalog_version = slot_data.get("catalog_version")
        if (
            catalog_version is not None
            and catalog_version != self._catalog.catalog_version
        ):
            raise SlotDataSchemaError(
                f"slot_data catalog_version {catalog_version!r} != "
                f"catalog's {self._catalog.catalog_version}"
            )
        self._sink.emit("slot_data validated")

    # message pump

    async def pump(
        self,
        *,
        max_messages: int | None = None,
        idle_timeout: float | None = 2.0,
    ) -> int:
        """Receive and dispatch frames; return the number processed.

        Stops when the transport closes, after ``max_messages`` frames, or after ``idle_timeout`` seconds without
        a frame (the normal stop: a real server keeps the socket open and goes quiet). ``idle_timeout=None``
        blocks indefinitely, which only suits a transport whose ``recv`` raises on exhaustion.
        """
        processed = 0
        while not self._closed:
            if max_messages is not None and processed >= max_messages:
                break
            try:
                if idle_timeout is None:
                    commands = await self._recv()
                else:
                    commands = await asyncio.wait_for(self._recv(), timeout=idle_timeout)
            except (EOFError, ConnectionError):
                self._sink.emit("transport closed")
                break
            except asyncio.TimeoutError:
                self._sink.emit("pump idle timeout; draining complete")
                break
            for cmd in commands:
                self._dispatch(cmd)
            processed += 1
        return processed

    def _dispatch(self, cmd: dict[str, Any]) -> None:
        name = cmd.get("cmd")
        handler = {
            "ReceivedItems": self._on_received_items,
            "RoomUpdate": self._on_room_update,
            "PrintJSON": self._on_print_json,
            "DataPackage": self._on_data_package,
            "Print": self._on_print,
            "Bounced": self._on_bounced,
            "RoomInfo": lambda c: None,  # a late RoomInfo is ignored
            "LocationInfo": self._on_location_info,
            "InvalidPacket": self._on_invalid_packet,
        }.get(name)
        if handler is None:
            self._sink.emit(f"ignored unhandled cmd {name!r}")
            return
        if not self._slot_accepted and name in ("ReceivedItems", "RoomUpdate"):
            raise ProtocolError(f"{name} before slot_validator accepted slot_data (fail closed)")
        handler(cmd)

    def _on_received_items(self, cmd: dict[str, Any]) -> None:
        """Journal ReceivedItems, deduplicated by server index.

        ``index`` is the position in the server's list of the first item; index 0 is a full replay. Unknown item
        ids are journalled (so indices stay consistent) but quarantined and never acted on.
        """
        index = cmd.get("index")
        if not is_strict_int(index) or index < 0:
            self._sink.emit(f"ReceivedItems bad index {index!r}: ignoring")
            return
        raw_items = cmd.get("items")
        if not isinstance(raw_items, list):
            self._sink.emit("ReceivedItems missing items list: ignoring")
            return

        # Parse all-or-nothing: a malformed record drops the whole frame so a batch is never partially committed.
        try:
            items = [NetworkItem.from_wire(it) for it in raw_items]
        except ProtocolError as exc:
            self._sink.emit(f"ReceivedItems malformed item: {exc}: ignoring frame")
            return

        if index == 0:
            prior = self._journal.highest_receipt_index()
            if prior >= 0:
                self._sink.emit(
                    f"ReceivedItems index 0 full replay ({len(items)} items; "
                    f"journal had up to index {prior})"
                )

        quarantined = 0
        unknown_ids: list[int] = []
        batch = []
        for it in items:
            if not self._catalog.is_known_item(it.item):
                quarantined += 1
                unknown_ids.append(it.item)
            item_id = it.item if self._receipt_item_id is None else self._receipt_item_id(it.item)
            batch.append((item_id, it.location, it.player, it.flags))

        try:
            newly = self._journal.record_receipt_batch(index, batch)
        except ReceiptConflict as exc:
            # A conflicting history is a stop condition.
            self._sink.emit(f"RECEIPT CONFLICT (fail closed): {exc}")
            raise
        if unknown_ids:
            self._journal.quarantine(
                "unknown_item_id",
                f"ReceivedItems index={index} contained unknown AP item id(s): "
                f"{sorted(set(unknown_ids))}",
            )
        self._sink.emit(
            f"ReceivedItems index={index} items={len(items)} "
            f"new={newly} quarantined_unknown={quarantined}"
        )

    def _on_room_update(self, cmd: dict[str, Any]) -> None:
        checked = cmd.get("checked_locations")
        if isinstance(checked, list):
            valid = [c for c in checked if isinstance(c, int)]
            moved = self._journal.sync_confirmed_from_server(valid)
            if moved:
                self._sink.emit(f"RoomUpdate confirmed {moved} checks")

    def _on_location_info(self, cmd: dict[str, Any]) -> None:
        locs = cmd.get("locations")
        count = len(locs) if isinstance(locs, list) else 0
        for ent in locs if isinstance(locs, list) else ():   # only replies to our own scout
            try:
                loc, item, player, flags = (
                    ent.get("location"), ent.get("item"), ent.get("player"), ent.get("flags", 0)
                )
                if any(isinstance(v, bool) or not isinstance(v, int) for v in (loc, item, player, flags)):
                    continue
                if loc in self._scout_sent:
                    self.scout_results[loc] = {"item": item, "player": player, "flags": flags}
            except Exception:  # noqa: BLE001 - display only
                continue
        self._sink.emit(f"LocationInfo {count} locations (read-only)")

    def _on_print_json(self, cmd: dict[str, Any]) -> None:
        # Queue ItemSends that concern our slot (finder or receiver) for the in-game feed; chat is not rendered.
        self._sink.emit(f"PrintJSON type={cmd.get('type')!r}")
        if cmd.get("type") != "ItemSend":
            return
        try:
            item, recv = cmd.get("item"), cmd.get("receiving")
            if not isinstance(item, dict) or self._slot_id is None:
                return
            vals = {k: item.get(k) for k in ("item", "location", "player")}
            if any(isinstance(v, bool) or not isinstance(v, int) for v in vals.values()) \
                    or not is_strict_int(recv):
                return
            if self._slot_id not in (vals["player"], recv):
                return
            flags = item.get("flags")
            self._item_sends.append({
                "item": vals["item"], "location": vals["location"], "finder": vals["player"],
                "receiver": recv, "flags": flags if isinstance(flags, int) else 0,
            })
        except Exception:  # noqa: BLE001 - display only
            pass

    def _on_data_package(self, cmd: dict[str, Any]) -> None:
        try:
            games = (cmd.get("data") or {}).get("games") or {}
            for g, tbl in games.items():
                if not isinstance(tbl, dict):
                    continue
                ent = {"items": {}, "locations": {}}
                for key, dst in (("item_name_to_id", "items"), ("location_name_to_id", "locations")):
                    for name, ident in (tbl.get(key) or {}).items():
                        if is_strict_int(ident):
                            ent[dst][ident] = str(name)
                self.datapackage[g] = ent
                self._dp_pending.discard(g)
            self._sink.emit(f"DataPackage games={sorted(games)}")
        except Exception as exc:  # noqa: BLE001 - display only
            self._dp_pending = set()
            self._sink.emit(f"DataPackage unreadable: {type(exc).__name__}")

    def _on_print(self, cmd: dict[str, Any]) -> None:
        self._sink.emit("Print (legacy)")

    def _on_bounced(self, cmd: dict[str, Any]) -> None:
        self._sink.emit("Bounced (ignored)")

    def _on_invalid_packet(self, cmd: dict[str, Any]) -> None:
        self._sink.emit(
            f"InvalidPacket from server: type={cmd.get('type')!r} "
            f"text={cmd.get('text')!r}"
        )

    # location checks

    async def send_location_checks(self, location_ids: Sequence[int]) -> None:
        """Send a LocationChecks for the given locations.

        Each location is journalled as pending before it is sent; the server ignores duplicate checks, so a
        resend is safe. Locations missing from the catalog are refused.
        """
        valid: list[int] = []
        for loc in location_ids:
            if not self._catalog.is_known_location(loc):
                self._sink.emit(f"refusing unknown location id {loc}")
                continue
            self._journal.mark_check_pending(loc)
            valid.append(loc)
        if not valid:
            self._sink.emit("no valid locations to check")
            return
        await self.send_commands([{"cmd": "LocationChecks", "locations": valid}])
        self._sink.emit(f"sent LocationChecks {valid}")

    async def send_sync(self) -> None:
        """Request a full ReceivedItems replay (index 0) to close gaps."""
        await self.send_commands([{"cmd": "Sync"}])
        self._sink.emit("sent Sync")

    async def resend_pending_checks(self) -> None:
        """Resend any unconfirmed checks (idempotent on the server)."""
        pending = self._journal.pending_checks()
        if pending:
            await self.send_commands([{"cmd": "LocationChecks", "locations": pending}])
            self._sink.emit(f"resent pending checks {pending}")

    async def close(self) -> None:
        self._closed = True
        await self._t.close()


# Real websockets transport (thin wrapper).


class _WebsocketTransport:
    """Adapts a ``websockets`` client connection to :class:`Transport`.

    ``websockets`` is imported lazily so the rest of the module does not need it installed.
    """

    def __init__(self, ws: Any) -> None:
        self._ws = ws

    async def send(self, data: str) -> None:
        await self._ws.send(data)

    async def recv(self) -> str:
        data = await self._ws.recv()
        if isinstance(data, bytes):
            return data.decode("utf-8")
        return data

    async def close(self) -> None:
        await self._ws.close()


async def connect_websocket(
    url: str,
    *,
    open_timeout: float = 10.0,
) -> tuple[_WebsocketTransport, Callable[[], Awaitable[None]]]:
    """Open a websockets connection to ``url``.

    ``url`` must pass :func:`bridge.config.validate_loopback_url` or, as an explicit opt-in,
    :func:`bridge.config.validate_remote_url`; ``wss://`` uses :func:`bridge.tls.client_context`. Returns the
    transport and a close coroutine. Callers validate first; this is the only place a socket is opened, so the
    URL is checked again here.
    """
    from .config import ConfigError, validate_loopback_url, validate_remote_url

    try:
        validate_loopback_url(url)
    except ConfigError:
        validate_remote_url(url)

    import websockets  # optional dependency, imported lazily

    from .tls import ssl_for

    ws = await asyncio.wait_for(
        websockets.connect(url, open_timeout=open_timeout, max_size=None, ssl=ssl_for(url)),
        timeout=open_timeout,
    )
    transport = _WebsocketTransport(ws)

    async def _close() -> None:
        await ws.close()

    return transport, _close
