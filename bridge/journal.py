"""SQLite-backed journal for the Pragmata AP bridge.

The journal is the bridge's durable local state: the bound experiment identity, receipts (deduplicated by server
list index), location checks (pending or confirmed), delivery intents with outcomes and the optional grant
binding. It never talks to the network or the game. It fails closed: a conflicting identity or receipt is
refused, an unresolved delivery intent becomes ``ambiguous`` and blocks retries, and a write here is never a
server acknowledgement or a grant. :meth:`Journal.read_validated_grant_for_publication` is the only read a
publisher may consult; the grant-binding columns exist only after an explicit :func:`init_grant_binding`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Iterable, Iterator, Sequence

from . import SCHEMA_VERSION
from .journal_delivery import DeliveryMixin
from .journal_events import AcceptedEventsMixin
from .journal_records import (
    SUPPORTED_DELIVERY_ITEM_ID,
    AcceptedEvent,
    AcceptedEventConflict,
    CheckState,
    DeliveryError,
    DeliveryState,
    GrantBindingStateError,
    Identity,
    IdentityConflict,
    JournalError,
    Receipt,
    ReceiptConflict,
    ValidatedGrant,
)
from .journal_save_tracking import SaveTrackingMixin
from .journal_schema import _GRANT_BINDING_COLUMNS, _SAVE_TRACKING_SCHEMA, _SCHEMA, _SLOT_SNAPSHOT_SCHEMA
from .journal_transport import TransportMixin

__all__ = [
    "JournalError",
    "IdentityConflict",
    "ReceiptConflict",
    "AcceptedEventConflict",
    "DeliveryError",
    "GrantBindingStateError",
    "ValidatedGrant",
    "DeliveryState",
    "CheckState",
    "Identity",
    "Receipt",
    "AcceptedEvent",
    "Journal",
    "SUPPORTED_DELIVERY_ITEM_ID",
    "init_grant_binding",
    "grant_binding_initialized",
]


class Journal(AcceptedEventsMixin, DeliveryMixin, TransportMixin, SaveTrackingMixin):
    """A durable, fail-closed journal backed by SQLite.

    Use as a context manager or call :meth:`close` explicitly. All public
    mutating methods commit their own transaction so that a crash mid-call
    leaves a consistent on-disk state.
    """

    def __init__(self, path: str, *, timeout: float = 5.0) -> None:
        self._path = path
        # A missing or empty journal file (or ":memory:") is "fresh". Fresh plus a non-empty AP received-items
        # history is the quarantine condition: our durable state was lost while the server still has items for us.
        try:
            self._created_fresh = path == ":memory:" or (
                not os.path.exists(path)
            ) or os.path.getsize(path) == 0
        except OSError:
            self._created_fresh = False
        # isolation_level=None: autocommit is off; transactions are explicit BEGIN/COMMIT.
        self._conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._init_schema()

    # -- lifecycle --

    def _init_schema(self) -> None:
        # executescript commits implicitly, so it must not run inside our explicit BEGIN/COMMIT block.
        self._conn.executescript(_SCHEMA)
        self._has_acq_binding = self._migrate_acq_binding()
        # Unlike acq_binding, the grant-binding columns are only detected here; init_grant_binding adds them.
        self._has_grant_binding = self._detect_grant_binding()
        # Likewise detected only; init_save_tracking adds the tables.
        self._has_save_tracking = self._detect_save_tracking()
        with self._transaction():
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif int(row["value"]) != SCHEMA_VERSION:
                raise JournalError(
                    f"journal schema_version {row['value']} != {SCHEMA_VERSION}"
                )

    def _accepted_events_columns(self) -> set[str]:
        return {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(accepted_events)")
        }

    def _deliveries_columns(self) -> set[str]:
        return {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(deliveries)")
        }

    def _detect_grant_binding(self) -> bool:
        """True only if every ``gb_*`` column (and ``grant_bound``) is present; a partial set reports absent."""
        present = self._deliveries_columns()
        return all(name in present for name, _ in _GRANT_BINDING_COLUMNS)

    def _migrate_acq_binding(self) -> bool:
        """Idempotently add the nullable ``acq_binding`` column; report whether it is present.

        Existing rows keep NULL, which the replay policy treats as having no durable authority. If the ALTER
        fails, a requested binding cannot be stored and acceptance fails closed.
        """
        if "acq_binding" in self._accepted_events_columns():
            return True
        try:
            # DDL auto-commits, so it stays outside the transaction helper.
            self._conn.execute("ALTER TABLE accepted_events ADD COLUMN acq_binding TEXT")
        except sqlite3.OperationalError:
            # Read-only DB or a concurrent migrator: fall back to whatever exists.
            return "acq_binding" in self._accepted_events_columns()
        return True

    @property
    def created_fresh(self) -> bool:
        """True if the journal file did not exist (or was empty) when opened."""
        return self._created_fresh

    @property
    def grant_binding_enabled(self) -> bool:
        """True iff the grant-binding columns are present (see :func:`init_grant_binding`).

        Recording an unbound intent does not need it; recording a binding and every validated read do.
        """
        return self._has_grant_binding

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    class _Tx:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __enter__(self) -> sqlite3.Connection:
            self._conn.execute("BEGIN IMMEDIATE")
            return self._conn

        def __exit__(self, exc_type: object, *_: object) -> None:
            if exc_type is None:
                self._conn.execute("COMMIT")
            else:
                self._conn.execute("ROLLBACK")

    def _transaction(self) -> "Journal._Tx":
        return Journal._Tx(self._conn)

    # -- identity --

    def bind_identity(self, identity: Identity) -> Identity:
        """Bind the journal to an experiment identity, or verify it matches.

        The first call writes the identity. Later calls must present a matching ``key_tuple`` or
        :class:`IdentityConflict` is raised. The save attestation may be updated freely (re-armed) and is returned
        as stored.
        """
        existing = self.get_identity()
        if existing is None:
            with self._transaction():
                self._conn.execute(
                    "INSERT INTO identity "
                    "(id, schema_version, game, seed, team, slot, "
                    " save_attestation, bound_at) "
                    "VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        identity.schema_version,
                        identity.game,
                        identity.seed,
                        identity.team,
                        identity.slot,
                        identity.save_attestation,
                        time.time(),
                    ),
                )
            return identity

        if existing.key_tuple() != identity.key_tuple():
            raise IdentityConflict(
                "journal is bound to a different experiment identity: "
                f"stored={existing.key_tuple()} incoming={identity.key_tuple()}"
            )
        # Same experiment: only the advisory attestation may change.
        if existing.save_attestation != identity.save_attestation:
            with self._transaction():
                self._conn.execute(
                    "UPDATE identity SET save_attestation = ? WHERE id = 1",
                    (identity.save_attestation,),
                )
            return Identity(
                schema_version=existing.schema_version,
                game=existing.game,
                seed=existing.seed,
                team=existing.team,
                slot=existing.slot,
                save_attestation=identity.save_attestation,
            )
        return existing

    def get_identity(self) -> Identity | None:
        row = self._conn.execute(
            "SELECT schema_version, game, seed, team, slot, save_attestation "
            "FROM identity WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return Identity(
            schema_version=row["schema_version"],
            game=row["game"],
            seed=row["seed"],
            team=row["team"],
            slot=row["slot"],
            save_attestation=row["save_attestation"],
        )

    # -- receipts --

    def record_receipt(
        self,
        index: int,
        item_id: int,
        location_id: int,
        sender_player: int,
        flags: int,
        *,
        received_at: float | None = None,
    ) -> bool:
        """Record one received item at a server list index.

        Returns True if newly recorded, False for an identical replay. Raises :class:`ReceiptConflict` if the
        index already holds a different item. The index is the key, so repeated item ids are fine.
        """
        if index < 0:
            raise JournalError(f"receipt index must be >= 0, got {index}")
        ts = time.time() if received_at is None else received_at
        existing = self._conn.execute(
            "SELECT item_id, location_id, sender_player, flags "
            "FROM receipts WHERE idx = ?",
            (index,),
        ).fetchone()
        if existing is not None:
            if (
                existing["item_id"] == item_id
                and existing["location_id"] == location_id
                and existing["sender_player"] == sender_player
            ):
                return False  # idempotent replay of the same receipt
            raise ReceiptConflict(
                f"receipt index {index} already holds a different item: "
                f"stored item_id={existing['item_id']} "
                f"location_id={existing['location_id']} "
                f"sender={existing['sender_player']}; "
                f"incoming item_id={item_id} location_id={location_id} "
                f"sender={sender_player}"
            )
        with self._transaction():
            self._conn.execute(
                "INSERT INTO receipts "
                "(idx, item_id, location_id, sender_player, flags, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (index, item_id, location_id, sender_player, flags, ts),
            )
        return True

    def record_receipt_batch(
        self,
        start_index: int,
        items: Sequence[tuple[int, int, int, int]],
        *,
        received_at: float | None = None,
    ) -> int:
        """Record a contiguous batch of receipts starting at ``start_index``.

        ``items`` holds ``(item_id, location_id, sender_player, flags)`` tuples as in a ``ReceivedItems`` message.
        Returns the count of newly recorded receipts; a conflict rolls back the whole batch.
        """
        ts = time.time() if received_at is None else received_at
        newly = 0
        with self._transaction():
            for offset, (item_id, location_id, sender_player, flags) in enumerate(items):
                index = start_index + offset
                existing = self._conn.execute(
                    "SELECT item_id, location_id, sender_player "
                    "FROM receipts WHERE idx = ?",
                    (index,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["item_id"] == item_id
                        and existing["location_id"] == location_id
                        and existing["sender_player"] == sender_player
                    ):
                        continue
                    raise ReceiptConflict(
                        f"receipt index {index} already holds a different item "
                        f"(batch starting at {start_index})"
                    )
                self._conn.execute(
                    "INSERT INTO receipts "
                    "(idx, item_id, location_id, sender_player, flags, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (index, item_id, location_id, sender_player, flags, ts),
                )
                newly += 1
        return newly

    def highest_receipt_index(self) -> int:
        """Return the highest recorded receipt index, or -1 if none."""
        row = self._conn.execute("SELECT MAX(idx) AS m FROM receipts").fetchone()
        return -1 if row["m"] is None else int(row["m"])

    def receipt_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS c FROM receipts").fetchone()
        return int(row["c"])

    def missing_indices(self, upto: int) -> list[int]:
        """Return indices in ``[0, upto)`` that have no recorded receipt (gaps that warrant a ``Sync``)."""
        present = {
            int(r["idx"])
            for r in self._conn.execute(
                "SELECT idx FROM receipts WHERE idx < ?", (upto,)
            )
        }
        return [i for i in range(upto) if i not in present]

    def iter_receipts(self) -> Iterator[Receipt]:
        for row in self._conn.execute(
            "SELECT idx, item_id, location_id, sender_player, flags, received_at "
            "FROM receipts ORDER BY idx"
        ):
            yield Receipt(
                index=row["idx"],
                item_id=row["item_id"],
                location_id=row["location_id"],
                sender_player=row["sender_player"],
                flags=row["flags"],
                received_at=row["received_at"],
            )

    # -- checks --

    def mark_check_pending(self, location_id: int) -> None:
        """Record that we intend to (or did) send a LocationCheck; never downgrades a confirmed check."""
        now = time.time()
        with self._transaction():
            row = self._conn.execute(
                "SELECT state FROM checks WHERE location_id = ?", (location_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO checks (location_id, state, first_seen, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (location_id, CheckState.PENDING.value, now, now),
                )
            elif row["state"] == CheckState.PENDING.value:
                self._conn.execute(
                    "UPDATE checks SET updated_at = ? WHERE location_id = ?",
                    (now, location_id),
                )

    def mark_check_confirmed(self, location_id: int) -> None:
        """Record that the server reports this location as checked."""
        now = time.time()
        with self._transaction():
            row = self._conn.execute(
                "SELECT state FROM checks WHERE location_id = ?", (location_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO checks (location_id, state, first_seen, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (location_id, CheckState.CONFIRMED.value, now, now),
                )
            else:
                self._conn.execute(
                    "UPDATE checks SET state = ?, updated_at = ? "
                    "WHERE location_id = ?",
                    (CheckState.CONFIRMED.value, now, location_id),
                )

    def check_state(self, location_id: int) -> CheckState | None:
        row = self._conn.execute(
            "SELECT state FROM checks WHERE location_id = ?", (location_id,)
        ).fetchone()
        return None if row is None else CheckState(row["state"])

    def pending_checks(self) -> list[int]:
        """Location ids we should (re)send because they are not confirmed."""
        return [
            int(r["location_id"])
            for r in self._conn.execute(
                "SELECT location_id FROM checks WHERE state = ? ORDER BY location_id",
                (CheckState.PENDING.value,),
            )
        ]

    def confirmed_checks(self) -> list[int]:
        return [
            int(r["location_id"])
            for r in self._conn.execute(
                "SELECT location_id FROM checks WHERE state = ? ORDER BY location_id",
                (CheckState.CONFIRMED.value,),
            )
        ]

    def sync_confirmed_from_server(self, checked_location_ids: Iterable[int]) -> int:
        """Mark all server-reported checked locations as confirmed.

        Returns the number of locations newly moved to confirmed.
        """
        moved = 0
        now = time.time()
        with self._transaction():
            for location_id in checked_location_ids:
                row = self._conn.execute(
                    "SELECT state FROM checks WHERE location_id = ?",
                    (location_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO checks "
                        "(location_id, state, first_seen, updated_at) "
                        "VALUES (?, ?, ?, ?)",
                        (location_id, CheckState.CONFIRMED.value, now, now),
                    )
                    moved += 1
                elif row["state"] != CheckState.CONFIRMED.value:
                    self._conn.execute(
                        "UPDATE checks SET state = ?, updated_at = ? "
                        "WHERE location_id = ?",
                        (CheckState.CONFIRMED.value, now, location_id),
                    )
                    moved += 1
        return moved

    # -- quarantine (fail closed; never an action) --

    def quarantine(self, kind: str, detail: str) -> int:
        """Append a durable "we refused to act" note for operator review; return the new row id."""
        now = time.time()
        with self._transaction():
            cur = self._conn.execute(
                "INSERT INTO quarantine (kind, detail, logged_at) VALUES (?, ?, ?)",
                (kind, detail, now),
            )
            return int(cur.lastrowid)

    def quarantine_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM quarantine"
        ).fetchone()
        return int(row["c"])

    def quarantine_entries(self) -> list[dict[str, object]]:
        return [
            {
                "id": int(r["id"]),
                "kind": r["kind"],
                "detail": r["detail"],
                "logged_at": float(r["logged_at"]),
            }
            for r in self._conn.execute(
                "SELECT id, kind, detail, logged_at FROM quarantine ORDER BY id"
            )
        ]

    # -- diagnostics --

    def get_meta(self, key: str) -> "str | None":
        """A per-profile runner flag from the ``meta`` table (e.g. ``tutorial_done``); None when unset."""
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
        return None if row is None else row["value"]

    def set_meta(self, key: str, value: str) -> None:
        """Write a per-profile runner flag to the ``meta`` table (never touches ``schema_version``)."""
        if key == "schema_version":
            raise JournalError("schema_version is not writable")
        with self._transaction():
            self._conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (str(key), str(value)))

    def summary(self) -> dict[str, object]:
        """A small JSON-serialisable snapshot for diagnostics (no secrets)."""
        identity = self.get_identity()
        return {
            "schema_version": SCHEMA_VERSION,
            "bound": identity is not None,
            "seed": identity.seed if identity else None,
            "slot": identity.slot if identity else None,
            "team": identity.team if identity else None,
            "receipts": self.receipt_count(),
            "highest_index": self.highest_receipt_index(),
            "pending_checks": len(self.pending_checks()),
            "confirmed_checks": len(self.confirmed_checks()),
            "accepted_events": self.accepted_event_count(),
            "ambiguous_delivery": self.has_blocking_ambiguous_delivery(),
            "quarantined": self.quarantine_count(),
        }

    def summary_json(self) -> str:
        return json.dumps(self.summary(), sort_keys=True)



def grant_binding_initialized(journal: "Journal") -> bool:
    """True iff ``journal``'s ``deliveries`` table carries the grant-binding columns; adds nothing."""
    if not isinstance(journal, Journal):
        raise GrantBindingStateError(
            f"journal must be a bridge.journal.Journal, got {type(journal).__name__}"
        )
    return journal._has_grant_binding  # noqa: SLF001


def init_grant_binding(journal: "Journal") -> "Journal":
    """Explicitly add the optional grant-binding columns to ``deliveries``; return the journal.

    Plain construction never adds them. Existing rows keep ``grant_bound = 0`` and NULL ``gb_*`` cells, which the
    read API refuses. Idempotent. Raises :class:`GrantBindingStateError` if the columns cannot be added.
    """
    if not isinstance(journal, Journal):
        raise GrantBindingStateError(
            f"journal must be a bridge.journal.Journal, got {type(journal).__name__}"
        )
    conn = journal._conn  # noqa: SLF001
    present = journal._deliveries_columns()  # noqa: SLF001
    for name, decl in _GRANT_BINDING_COLUMNS:
        if name in present:
            continue
        try:
            # DDL auto-commits, so it stays outside the transaction helper.
            conn.execute(f"ALTER TABLE deliveries ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError as exc:
            # A concurrent initializer may have added it; otherwise fail closed.
            if name not in journal._deliveries_columns():  # noqa: SLF001
                raise GrantBindingStateError(
                    f"cannot add grant-binding column {name} to deliveries "
                    f"({exc}); refusing (the binding cannot be stored without it)"
                ) from exc
    journal._has_grant_binding = journal._detect_grant_binding()  # noqa: SLF001
    if not journal._has_grant_binding:  # noqa: SLF001
        raise GrantBindingStateError(
            "grant-binding columns are still not all present after init; refusing "
            "(fail closed)"
        )
    return journal


def init_save_tracking(journal: "Journal") -> "Journal":
    """Explicitly add the save-tracking tables (additive; schema_version unchanged).

    Pre-existing DELIVERED rows are stamped 'untracked' (save status unknown), so history is never re-delivered."""
    if not isinstance(journal, Journal):
        raise JournalError(f"journal must be a bridge.journal.Journal, got {type(journal).__name__}")
    fresh = not journal._has_save_tracking  # noqa: SLF001
    journal._conn.executescript(_SAVE_TRACKING_SCHEMA)  # noqa: SLF001
    journal._conn.executescript(_SLOT_SNAPSHOT_SCHEMA)  # noqa: SLF001
    journal._has_save_tracking = journal._detect_save_tracking()  # noqa: SLF001
    if not journal._has_save_tracking:  # noqa: SLF001
        raise JournalError("save-tracking tables still missing after init (fail closed)")
    if fresh:
        journal.stamp_delivered_rows(None, tracked=False)
    return journal
