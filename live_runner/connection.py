"""The Archipelago connection loop of the runner: connect, reconnect, poll the observer."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from bridge.native_session_grant import FAMILY_WEAPON
from bridge.stage_item_check_source import make_check_connection
from live_runner.constants import (
    RECONNECT_BACKOFF, RECONNECT_BUDGET_SECONDS, ReconnectBudgetExhausted, STATUS_EVERY_SECONDS, SessionError,
)
from live_runner.observer_io import status_line


def _conn_lost(exc: BaseException) -> bool:
    """websockets ``ConnectionClosed`` (matched by class name, no import) or a socket error."""
    return isinstance(exc, (ConnectionError, OSError)) or any(
        k.__name__ == "ConnectionClosed" for k in type(exc).__mro__)


def _transient(exc: BaseException) -> bool:
    """True for errors worth a reconnect (socket, ConnectionClosed, timeout, drained test transport)."""
    return _conn_lost(exc) or isinstance(exc, (TimeoutError, asyncio.TimeoutError, EOFError))


class TrackedTransport:
    """Mark a lost connection and turn it into ``ConnectionError`` so the pump stops cleanly.

    ``EOFError`` from a drained test transport passes through and is not a loss."""

    def __init__(self, transport: Any) -> None:
        self._t, self.lost = transport, False

    async def _guard(self, coro):
        try:
            return await coro
        except EOFError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _conn_lost(exc):
                self.lost = True
                raise ConnectionError("connection lost") from exc
            raise

    async def send(self, data: str) -> None:
        await self._guard(self._t.send(data))

    async def recv(self) -> str:
        return await self._guard(self._t.recv())

    async def close(self) -> None:
        await self._t.close()


async def run_live(sess: Any, reader: Any, *, connect: Callable, seed: str, slot: str, team: int,
                   password: Optional[str], interval: float, stop: Optional[Callable[[], bool]] = None,
                   echo: Callable[[str], None] = print,
                   reconnect_budget: float = RECONNECT_BUDGET_SECONDS) -> dict:
    async def open_conn(first: bool):
        transport, close = await connect()
        tr = TrackedTransport(transport)

        def same_slot_check(agreement) -> None:
            # Runs inside the slot validator: a changed slot fails closed before any ReceivedItems is journalled.
            if not sess.same_slot(agreement):
                raise SessionError("slot changed on reconnect")
        try:
            jf = sess.journal_families
            conn = make_check_connection(tr, sess.journal, sess.catalog, seed=seed, slot=slot,
                                      team=team, password=password,
                                      journal_families=jf - {FAMILY_WEAPON},
                                      slot_check=None if first else same_slot_check)
            conn.datapackage = sess.__dict__.setdefault("datapackage", {})   # shared across reconnects
            if FAMILY_WEAPON in jf:                      # weapon receipts are journalled as 2^48 + weapon id
                conn._receipt_item_id = sess.weapon_receipt_mapper(conn._receipt_item_id)
            await conn.run_until_connected()             # validate_slot_data and the same-slot check run in here
            sess.player_names, sess.own_slot_id = conn.player_names, conn.slot_id   # notify text only
            if first:
                sess.attach_slot(conn.slot_agreement)
            elif not sess.same_slot(conn.slot_agreement):
                raise SessionError("slot changed on reconnect")
            await sess.resend_all(conn)                  # on start, resume and reconnect, resend every pending check
            sess.feed_conn = conn
            await conn.request_datapackage()             # other games' names for the feed; best effort
            await sess.scout_stamp_shop(conn)            # Stamp Club shop display and reserve, best effort
        except BaseException:
            await close()
            raise
        return conn, tr, close

    async def round_trip() -> None:
        nonlocal conn
        if conn is not None:
            try:
                await sess.send_new(conn)
                await conn.pump(idle_timeout=0.01)
                sess.process_item_sends(conn)
            except Exception as exc:  # noqa: BLE001
                if not _conn_lost(exc):
                    raise
            if tr.lost:
                sess.counters["connection_lost"] += 1
                sess.log("connection_lost")
                try:
                    await close()
                except Exception:  # noqa: BLE001 - already gone
                    pass
                conn = None
        sess.process_receipts()

    if getattr(sess, "stop_watch", None) is not None:
        sess.stop_watch.check()
    conn, tr, close = await open_conn(True)
    sess.log("connected")
    backoff, next_try = RECONNECT_BACKOFF[0], time.monotonic() + RECONNECT_BACKOFF[0]
    outage_t0, attempt = time.monotonic(), 0
    try:
        last_status = 0.0
        while True:
            t0 = time.monotonic()
            item = reader.read()
            if item is not None:
                sess.observe(*item)
            if conn is None and t0 >= next_try:
                attempt += 1
                try:
                    conn, tr, close = await open_conn(False)
                except Exception as exc:  # noqa: BLE001 - classified below
                    sess.counters["reconnect_failures"] += 1
                    name = type(exc).__name__
                    if not _transient(exc):              # identity, receipt, slot or protocol error: fatal
                        sess.counters["reconnect_fatal"] += 1
                        sess.log("reconnect_attempt", attempt=attempt, ok=False, error=name, fatal=True)
                        echo(f"reconnect attempt={attempt} fatal error={name}; stopping")
                        raise
                    backoff = min(backoff * 2, RECONNECT_BACKOFF[1])
                    sess.log("reconnect_attempt", attempt=attempt, ok=False, error=name, backoff=backoff)
                    echo(f"reconnect attempt={attempt} failed error={name} next_in={backoff:g}s")
                    if time.monotonic() - outage_t0 > reconnect_budget:
                        sess.log("reconnect_budget_exhausted", attempts=attempt)
                        raise ReconnectBudgetExhausted(
                            f"{attempt} reconnect attempts over {reconnect_budget:g} s failed (last {name})")
                else:
                    sess.counters["reconnects"] += 1
                    sess.log("reconnect_attempt", attempt=attempt, ok=True)
                    sess.log("reconnected")
                    backoff = RECONNECT_BACKOFF[0]
                next_try = time.monotonic() + backoff
            was_up = conn is not None
            await round_trip()
            sess.maybe_renew_lease()
            if was_up and conn is None:
                next_try = time.monotonic() + backoff
                outage_t0, attempt = time.monotonic(), 0
            if time.monotonic() - last_status >= STATUS_EVERY_SECONDS:
                echo(status_line(sess.write_status()))
                last_status = time.monotonic()
            if getattr(sess, "stop_watch", None) is not None:
                sess.stop_watch.check()
            done = bool(stop()) if stop is not None else False
            if reader.exhausted or done:
                await round_trip()
                while sess._futs:                        # let queued grants finish, then run one last round
                    await sess.wait_grants()
                    await round_trip()
                break
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - t0)))
    finally:
        sess.counters.update({"reader_" + k: v for k, v in getattr(reader, "counts", {}).items()})
        if conn is not None:
            await close()
        sess.connected = False                           # the link is closed on every exit path
    return sess.summary()
