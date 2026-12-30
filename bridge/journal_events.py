"""Accepted acquisition events (atomic event + pending check) for the Journal.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Iterator

from .journal_records import AcceptedEvent, AcceptedEventConflict, CheckState, JournalError


class AcceptedEventsMixin:
    """Accepted acquisition event methods of the Journal."""

    # -- accepted acquisition events (atomic event + pending check) --

    def accept_event_and_mark_pending(
        self,
        event_key: str,
        location_id: int,
        *,
        item_id: int | None = None,
        detail: str | None = None,
        acq_binding: str | None = None,
    ) -> bool:
        """Atomically record an accepted acquisition event and mark its check pending.

        The event, its ``acq_binding`` and the pending check commit together, so a crash cannot leave one
        without the others.

        ``acq_binding`` is an optional token derived from the operator save attestation and the
        run/seed/team/slot/writer binding that authorised the acceptance; a later reconnect must present it
        unchanged to resend the pending check. Omitting it stores NULL. If a binding is given but the table has
        no ``acq_binding`` column, acceptance fails closed.

        Returns ``True`` for a newly accepted event, ``False`` for a replay of the same ``(event_key,
        location_id)``. Raises :class:`AcceptedEventConflict` if the event_key already maps to another location.
        The pending-check write behaves like :meth:`mark_check_pending`.
        """
        if not event_key:
            raise JournalError("event_key must be a non-empty string")
        if not isinstance(location_id, int) or location_id <= 0:
            raise JournalError(f"location_id must be a positive int, got {location_id!r}")
        if acq_binding is not None and not self._has_acq_binding:
            raise JournalError(
                "cannot durably bind acquisition authorization: this journal's "
                "accepted_events table has no acq_binding column (legacy/read-only "
                "DB); refusing to accept without persisting the binding"
            )

        existing = self._conn.execute(
            "SELECT location_id FROM accepted_events WHERE event_key = ?",
            (event_key,),
        ).fetchone()
        if existing is not None:
            if int(existing["location_id"]) == location_id:
                return False  # idempotent replay of the same accepted event
            raise AcceptedEventConflict(
                f"event_key {event_key!r} already accepted for location "
                f"{existing['location_id']}, cannot rebind to {location_id}"
            )

        now = time.time()
        with self._transaction():
            # Re-check under the write lock: the read above was unlocked.
            row = self._conn.execute(
                "SELECT location_id FROM accepted_events WHERE event_key = ?",
                (event_key,),
            ).fetchone()
            if row is not None:
                if int(row["location_id"]) == location_id:
                    return False
                raise AcceptedEventConflict(
                    f"event_key {event_key!r} already accepted for location "
                    f"{row['location_id']}, cannot rebind to {location_id}"
                )
            if self._has_acq_binding:
                self._conn.execute(
                    "INSERT INTO accepted_events "
                    "(event_key, location_id, item_id, detail, accepted_at, acq_binding) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (event_key, location_id, item_id, detail, now, acq_binding),
                )
            else:
                # Legacy DB without the binding column.
                self._conn.execute(
                    "INSERT INTO accepted_events "
                    "(event_key, location_id, item_id, detail, accepted_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (event_key, location_id, item_id, detail, now),
                )
            # Same transaction; never downgrades a confirmed check.
            check = self._conn.execute(
                "SELECT state FROM checks WHERE location_id = ?", (location_id,)
            ).fetchone()
            if check is None:
                self._conn.execute(
                    "INSERT INTO checks (location_id, state, first_seen, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (location_id, CheckState.PENDING.value, now, now),
                )
            elif check["state"] == CheckState.PENDING.value:
                self._conn.execute(
                    "UPDATE checks SET updated_at = ? WHERE location_id = ?",
                    (now, location_id),
                )
        return True

    def is_event_accepted(self, event_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM accepted_events WHERE event_key = ? LIMIT 1",
            (event_key,),
        ).fetchone()
        return row is not None

    def _acq_binding_of(self, row: sqlite3.Row) -> str | None:
        """Read the optional binding from a row (``None`` on a legacy schema)."""
        if not self._has_acq_binding:
            return None
        value = row["acq_binding"]
        return None if value is None else str(value)

    def _row_to_accepted_event(self, row: sqlite3.Row) -> AcceptedEvent:
        return AcceptedEvent(
            event_key=row["event_key"],
            location_id=int(row["location_id"]),
            item_id=None if row["item_id"] is None else int(row["item_id"]),
            detail=row["detail"],
            accepted_at=float(row["accepted_at"]),
            acq_binding=self._acq_binding_of(row),
        )

    def accepted_event(self, event_key: str) -> AcceptedEvent | None:
        row = self._conn.execute(
            "SELECT * FROM accepted_events WHERE event_key = ?",
            (event_key,),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_accepted_event(row)

    def acquisition_binding(self, event_key: str) -> str | None:
        """Return the durable acquisition binding, or ``None`` (no such event, or a legacy acceptance).

        Check :meth:`is_event_accepted` first to tell the two apart.
        """
        ev = self.accepted_event(event_key)
        return None if ev is None else ev.acq_binding

    def accepted_event_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM accepted_events"
        ).fetchone()
        return int(row["c"])

    def iter_accepted_events(self) -> Iterator[AcceptedEvent]:
        for row in self._conn.execute(
            "SELECT * FROM accepted_events ORDER BY accepted_at, event_key"
        ):
            yield self._row_to_accepted_event(row)
