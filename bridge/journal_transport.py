"""Native transport status and grant-binding read API for the Journal.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations

import sqlite3
import time

from .journal_records import DeliveryState, GrantBindingStateError, ValidatedGrant, _require_sqlite_index
from .journal_schema import _GB_BINDING_FIELD_COLUMNS, _GRANT_BINDING_REQUIRED_CELLS
from .snapshot_checks import is_strict_int


# --- typed-cell readers for the grant-binding columns ---
#
# SQLite cells can hold a type other than the declared one. The grant read path reads each cell through one of
# these and refuses a wrong type (``bool`` is not an int).


def _require_tr_string(value: object, name: str) -> str:
    """A non-empty transport status string of at most 4096 chars."""
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantBindingStateError(f"transport {name} must be a string")
    if not value:
        raise GrantBindingStateError(f"transport {name} must be non-empty")
    if len(value) > 4096:
        raise GrantBindingStateError(f"transport {name} exceeds 4096 chars")
    return value


# Native dispositions of a terminal transport response, mapped to the delivery state independently of transport
# completion (see record_transport_response):
#   'none'                -> FAILED  (round-tripped, no native effect; non-blocking)
#   'ambiguous'           -> AMBIGUOUS (a possible call with uncertain effect; blocks)
#   'delivered_in_memory' -> DELIVERED (exact measured delta; never persistence)
_TRANSPORT_NATIVE_DISPOSITIONS = frozenset(
    ("none", "ambiguous", "delivered_in_memory")
)


def _format_transport_facts(
    *, transport_completed: bool, native_disposition: str,
    native_facts: "dict | None", detail: str | None,
) -> str:
    """Build the bounded facts line stored in ``tr_detail``.

    It records the call and quantity facts of the native attempt next to the transport completion and
    disposition, so the row says why it resolved as it did. Unknown numbers render as ``unknown``, never 0.
    """
    f = native_facts if isinstance(native_facts, dict) else {}

    def _num(key: str) -> str:
        v = f.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "unknown"
        if isinstance(v, float) and not (v == v and v not in (float("inf"), float("-inf"))):
            return "unknown"
        return str(int(v)) if float(v).is_integer() else repr(v)

    def _flag(key: str) -> str:
        v = f.get(key)
        return "true" if v is True else ("false" if v is False else "unknown")

    parts = [
        "pragmata.direct_id_grant_transport.v1 TERMINAL",
        f"transport_completed={'true' if transport_completed else 'false'}",
        f"native_disposition={native_disposition}",
        f"native_requested={_flag('native_requested')}",
        f"call_issued={_flag('call_issued')}",
        f"call_returned={_flag('call_returned')}",
        f"observed_delta={_flag('observed_delta')}",
        f"before={_num('before_qty')}",
        f"after={_num('after_qty')}",
        f"measured_delta={_num('measured_delta')}",
        "saved_persistence=false (never claimed; persistence is a separate user step)",
    ]
    line = "; ".join(parts)
    if detail:
        line = line + " | " + detail
    if len(line) > 4096:
        line = line[:4093] + "..."
    return line


def _require_int_cell(row: sqlite3.Row, column: str, delivery_id: int) -> int:
    value = row[column]
    if not is_strict_int(value):
        raise GrantBindingStateError(
            f"delivery {delivery_id} column {column} holds a non-integer cell "
            f"{value!r} ({type(value).__name__}); refusing a corrupt/foreign row "
            "(fail closed)"
        )
    return value


def _require_str_cell(row: sqlite3.Row, column: str, delivery_id: int) -> str:
    value = row[column]
    if not isinstance(value, str):
        raise GrantBindingStateError(
            f"delivery {delivery_id} column {column} holds a non-string cell "
            f"{value!r} ({type(value).__name__}); refusing a corrupt/foreign row "
            "(fail closed)"
        )
    return value


def _require_opt_str_cell(row: sqlite3.Row, column: str, delivery_id: int) -> str | None:
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str):
        raise GrantBindingStateError(
            f"delivery {delivery_id} column {column} holds a non-string/non-null "
            f"cell {value!r} ({type(value).__name__}); refusing a corrupt row "
            "(fail closed)"
        )
    return value



class TransportMixin:
    """Native transport status and publication read methods of the Journal."""

    # -- native transport status on the deliveries row --
    #
    # The grant-bound INTENT row is the durable claim of the one-shot native attempt. These methods stamp its
    # tr_* cells and, on a terminal response, move the row to DELIVERED/FAILED/AMBIGUOUS. This is transport
    # bookkeeping, never a grant, save or AP receipt.

    def record_transport_publication(
        self, delivery_id: int, *, attempt_key: str, sequence: int,
        native_requested: bool,
    ) -> None:
        """Stamp that the single transport request was published for this grant row.

        The row must be grant-bound and in ``INTENT`` with no publication recorded yet; a second stamp raises.
        Only the ``tr_*`` cells are written, so the row stays ``INTENT`` and a lost response leaves it unresolved
        and blocking, like a crash between intent and outcome.
        """
        if not self._has_grant_binding:
            raise GrantBindingStateError(
                "this journal has no grant-binding columns; call "
                "init_grant_binding(journal) before recording transport status"
            )
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        attempt_key = _require_tr_string(attempt_key, "attempt_key")
        sequence = _require_sqlite_index(sequence, name="sequence")
        if not isinstance(native_requested, bool):
            raise GrantBindingStateError("native_requested must be a strict bool")
        now = time.time()
        with self._transaction():
            row = self._conn.execute(
                "SELECT state, grant_bound, tr_status FROM deliveries "
                "WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise GrantBindingStateError(
                    f"no delivery with id {delivery_id}; refusing to record a "
                    "transport publication for an unknown delivery"
                )
            flag = row["grant_bound"]
            if type(flag) is not int or isinstance(flag, bool) or flag != 1:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} is not grant-bound (grant_bound="
                    f"{flag!r}); refusing to record transport status on an "
                    "unbound/legacy row"
                )
            state = self._classify_delivery_state(row["state"])
            if state is not DeliveryState.INTENT:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} is in state {state.value}, not "
                    "'intent'; refusing to record a transport publication on a "
                    "non-intent row"
                )
            if row["tr_status"] is not None:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} already carries transport status "
                    f"{row['tr_status']!r}; the publish is one-shot and is not "
                    "re-recorded"
                )
            self._conn.execute(
                "UPDATE deliveries SET tr_status = ?, tr_published = 1, "
                "tr_attempt_key = ?, tr_sequence = ?, tr_native_requested = ? "
                "WHERE delivery_id = ? AND state = ?",
                (
                    "published", attempt_key, sequence,
                    1 if native_requested else 0, delivery_id,
                    DeliveryState.INTENT.value,
                ),
            )

    def record_transport_response(
        self, delivery_id: int, *, attempt_key: str,
        transport_completed: bool, native_disposition: str,
        detail: str | None = None, native_facts: "dict | None" = None,
    ) -> None:
        """Record the terminal transport response on the same row, write-once.

        ``transport_completed`` only says the handshake round-tripped and matched the published request; the
        delivery state is decided by ``native_disposition``:

          * ``'none'``: no native effect occurred (refused handshake, preparation request, gate refusal, or no
            call issued). The delivery resolves ``FAILED`` (non-blocking), never ``DELIVERED``.
          * ``'ambiguous'``: a call was or may have been issued but its effect is uncertain (fault after
            issuance, lost readback, missing, wrong or zero delta). The delivery resolves ``AMBIGUOUS`` and
            blocks globally; it is never retried.
          * ``'delivered_in_memory'``: the call returned and the measured delta was exactly the fixed target.
            The delivery resolves ``DELIVERED``. This is an in-memory observation only, not a persistence claim.

        A publication must already be stamped for this ``attempt_key`` and the row still be in ``INTENT``;
        otherwise it raises and changes nothing. The delivery state and terminal ``tr_status`` are written in
        one transaction, and ``tr_detail`` receives the facts line.
        """
        if not self._has_grant_binding:
            raise GrantBindingStateError(
                "this journal has no grant-binding columns; call "
                "init_grant_binding(journal) before recording transport status"
            )
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        attempt_key = _require_tr_string(attempt_key, "attempt_key")
        if not isinstance(transport_completed, bool):
            raise GrantBindingStateError("transport_completed must be a strict bool")
        if native_disposition not in _TRANSPORT_NATIVE_DISPOSITIONS:
            raise GrantBindingStateError(
                f"native_disposition must be one of "
                f"{sorted(_TRANSPORT_NATIVE_DISPOSITIONS)}, got {native_disposition!r}"
            )
        if detail is not None and not isinstance(detail, str):
            raise GrantBindingStateError("detail must be a string or None")
        # A refused transport has no native outcome, so only 'none' is possible.
        if not transport_completed and native_disposition != "none":
            raise GrantBindingStateError(
                "a refused transport (transport_completed=False) cannot carry a "
                f"{native_disposition!r} native disposition; refusing"
            )
        now = time.time()
        if native_disposition == "delivered_in_memory":
            target = DeliveryState.DELIVERED
            tr_terminal = "completed"
        elif native_disposition == "ambiguous":
            target = DeliveryState.AMBIGUOUS
            tr_terminal = "ambiguous"
        else:  # 'none': a round-tripped transport with no native effect (non-blocking)
            target = DeliveryState.FAILED
            tr_terminal = "completed" if transport_completed else "refused"
        facts_line = _format_transport_facts(
            transport_completed=transport_completed,
            native_disposition=native_disposition,
            native_facts=native_facts, detail=detail,
        )
        with self._transaction():
            row = self._conn.execute(
                "SELECT state, tr_status, tr_attempt_key FROM deliveries "
                "WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise GrantBindingStateError(
                    f"no delivery with id {delivery_id}; refusing to record a "
                    "transport response for an unknown delivery"
                )
            if row["tr_status"] != "published":
                raise GrantBindingStateError(
                    f"delivery {delivery_id} has transport status "
                    f"{row['tr_status']!r}, not 'published'; refusing to record a "
                    "response before a publication (or over a terminal status)"
                )
            if row["tr_attempt_key"] != attempt_key:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} transport attempt_key does not match "
                    "the recorded publication; refusing a response for a different "
                    "attempt"
                )
            current = self._classify_delivery_state(row["state"])
            if current is not DeliveryState.INTENT:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} is already terminal "
                    f"(state={current.value}); refusing to record a transport "
                    "response over it"
                )
            self._conn.execute(
                "UPDATE deliveries SET state = ?, resolved_at = ?, detail = ?, "
                "tr_status = ?, tr_detail = ? "
                "WHERE delivery_id = ? AND state = ?",
                (
                    target.value, now, facts_line, tr_terminal, facts_line,
                    delivery_id, DeliveryState.INTENT.value,
                ),
            )

    def read_transport_status(self, delivery_id: int) -> "dict | None":
        """Return the ``tr_*`` transport-status cells for ``delivery_id``, or None if the row or extension is absent.

        A plain read for tests and diagnostics; it validates nothing.
        """
        if not self._has_grant_binding:
            return None
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        row = self._conn.execute(
            "SELECT tr_status, tr_published, tr_attempt_key, tr_sequence, "
            "tr_native_requested, tr_detail FROM deliveries WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "tr_status": row["tr_status"],
            "tr_published": row["tr_published"],
            "tr_attempt_key": row["tr_attempt_key"],
            "tr_sequence": row["tr_sequence"],
            "tr_native_requested": row["tr_native_requested"],
            "tr_detail": row["tr_detail"],
        }

    # -- grant-binding read API for publication --

    def is_delivery_grant_bound(self, delivery_id: int) -> bool:
        """True iff the row exists, the extension is present and ``grant_bound == 1``.

        A flag read, not a validation: :meth:`read_validated_grant_for_publication` validates the binding.
        """
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        if not self._has_grant_binding:
            return False
        row = self._conn.execute(
            "SELECT grant_bound FROM deliveries WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            return False
        value = row["grant_bound"]
        # Only the integer 1 counts; NULL, REAL, TEXT or bool cells read as not bound.
        return type(value) is int and value == 1

    def read_validated_grant_for_publication(self, delivery_id: int) -> "ValidatedGrant":
        """Return re-validated preparation evidence for a grant-bound delivery row.

        The only read a native publisher may consult. It fails closed with :class:`GrantBindingStateError`
        unless the extension is present, the row exists and is still ``INTENT``, ``grant_bound`` is exactly the
        integer 1, every required ``gb_*`` cell is present and correctly typed, the rebuilt binding validates,
        the stored descriptor and binding segments equal the re-derived ones, and the receipt tuple and identity
        still match the live receipt and bound identity. The result is never native authority.
        """
        if not self._has_grant_binding:
            raise GrantBindingStateError(
                "this journal has no grant-binding columns; call "
                "init_grant_binding(journal) before reading a grant (fail closed)"
            )
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        with self._transaction():
            row = self._conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise GrantBindingStateError(
                    f"no delivery with id {delivery_id}; refusing to read a grant "
                    "for an unknown delivery (fail closed)"
                )
            # A grant is read only while the intent is open.
            state = self._classify_delivery_state(row["state"])
            if state is not DeliveryState.INTENT:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} is in state {state.value}, not "
                    "'intent'; refusing to read a grant for a non-intent row "
                    "(fail closed)"
                )
            flag = row["grant_bound"]
            if type(flag) is not int or isinstance(flag, bool) or flag != 1:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} is not grant-bound (grant_bound="
                    f"{flag!r}); refusing a legacy/null/unbound or bypass flag "
                    "(fail closed)"
                )
            bound = self._reconstruct_grant_binding_locked(row, delivery_id)
            self._verify_stored_segments_locked(row, bound, delivery_id)
            # Drift check against the live receipt and current identity.
            receipt_idx = bound.snapshot.receipt_idx
            live_receipt = self._conn.execute(
                "SELECT item_id, location_id, sender_player, flags "
                "FROM receipts WHERE idx = ?",
                (receipt_idx,),
            ).fetchone()
            if live_receipt is None:
                raise GrantBindingStateError(
                    f"the receipt at index {receipt_idx} bound to delivery "
                    f"{delivery_id} is no longer recorded; refusing (receipt drift)"
                )
            self._verify_binding_matches_live_locked(bound, live_receipt, receipt_idx)
            return ValidatedGrant(
                delivery_id=delivery_id,
                receipt_idx=receipt_idx,
                binding=bound,
                operator_authorization_ref=bound.operator_authorization_ref,
                operator_assertion=bound.operator_assertion,
            )

    def _reconstruct_grant_binding_locked(
        self, row: sqlite3.Row, delivery_id: int
    ) -> object:
        """Rebuild and re-validate the immutable binding from a row's ``gb_*`` cells.

        A NULL required cell is a partial or legacy binding and a wrong cell type is corruption; both refuse.
        Field validation is delegated to :func:`bridge.grant_binding.build_grant_binding`. Imports are lazy to
        avoid an import cycle.
        """
        from .grant_binding import GrantBindingError, build_grant_binding  # lazy
        from .allocation_attempts import AttemptBinding  # lazy
        from .receipt_snapshot import ReceiptSnapshot  # lazy

        for column in _GRANT_BINDING_REQUIRED_CELLS:
            if row[column] is None:
                raise GrantBindingStateError(
                    f"delivery {delivery_id} grant binding is partial/legacy: "
                    f"required column {column} is NULL; refusing (fail closed, no "
                    "backfill)"
                )
        snapshot = ReceiptSnapshot(
            receipt_idx=_require_int_cell(row, "receipt_idx", delivery_id),
            item_id=_require_int_cell(row, "gb_receipt_item_id", delivery_id),
            location_id=_require_int_cell(row, "gb_receipt_location_id", delivery_id),
            sender_player=_require_int_cell(row, "gb_receipt_sender_player", delivery_id),
            flags=_require_int_cell(row, "gb_receipt_flags", delivery_id),
            schema_version=_require_int_cell(row, "gb_identity_schema_version", delivery_id),
            game=_require_str_cell(row, "gb_identity_game", delivery_id),
            seed=_require_str_cell(row, "gb_identity_seed", delivery_id),
            team=_require_int_cell(row, "gb_identity_team", delivery_id),
            slot=_require_str_cell(row, "gb_identity_slot", delivery_id),
            save_attestation=_require_opt_str_cell(
                row, "gb_identity_save_attestation", delivery_id
            ),
        )
        binding_kwargs = {
            attr: _require_str_cell(row, column, delivery_id)
            for attr, column in _GB_BINDING_FIELD_COLUMNS
        }
        auth_ref = _require_str_cell(row, "gb_operator_authorization_ref", delivery_id)
        try:
            attempt_binding = AttemptBinding(**binding_kwargs)
            return build_grant_binding(
                snapshot, attempt_binding, operator_authorization_ref=auth_ref
            )
        except GrantBindingError as exc:
            raise GrantBindingStateError(
                f"delivery {delivery_id} grant binding is malformed: {exc}; "
                "refusing (fail closed, no upgrade/backfill)"
            ) from exc

    def _verify_stored_segments_locked(
        self, row: sqlite3.Row, bound: object, delivery_id: int
    ) -> None:
        """Refuse unless the stored descriptor and binding segments equal the ones re-derived from ``bound``.

        This catches a forged ``gb_binding_segment`` or tampered ``gb_descriptor_segment`` on a row whose other
        cells are consistent.
        """
        from .grant_binding import validate_grant_binding_segment, GrantBindingError  # lazy

        stored_descriptor = _require_str_cell(row, "gb_descriptor_segment", delivery_id)
        if stored_descriptor != bound.descriptor.binding_segment():
            raise GrantBindingStateError(
                f"delivery {delivery_id} gb_descriptor_segment is not the fixed "
                "grant descriptor's canonical segment; refusing a tampered/legacy "
                "descriptor (fail closed)"
            )
        stored_segment = _require_str_cell(row, "gb_binding_segment", delivery_id)
        try:
            validate_grant_binding_segment(stored_segment)
        except GrantBindingError as exc:
            raise GrantBindingStateError(
                f"delivery {delivery_id} gb_binding_segment is malformed: {exc}; "
                "refusing (fail closed)"
            ) from exc
        if stored_segment != bound.binding_segment():  # type: ignore[attr-defined]
            raise GrantBindingStateError(
                f"delivery {delivery_id} gb_binding_segment does not equal the "
                "segment re-derived from its own binding; refusing a forged/drifted "
                "segment (fail closed)"
            )
