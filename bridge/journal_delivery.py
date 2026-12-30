"""Delivery intent, grant binding helpers and resolution for the Journal.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations

import json
import sqlite3
import time

from .journal_records import (
    SUPPORTED_DELIVERY_ITEM_ID,
    DeliveryError,
    DeliveryState,
    GrantBindingStateError,
    _require_sqlite_index,
)
from .snapshot_checks import is_strict_int


class DeliveryMixin:
    """Delivery intent and resolution methods of the Journal."""

    # -- delivery intent --

    def _classify_delivery_state(self, raw: object) -> DeliveryState:
        """Map a stored state string to :class:`DeliveryState`; an unknown or corrupt value raises (fail closed)."""
        try:
            return DeliveryState(raw)
        except ValueError:
            raise DeliveryError(
                f"journal has a delivery row with an unknown/corrupt state "
                f"{raw!r}; refusing to proceed (fail closed)"
            )

    def record_delivery_intent(
        self,
        receipt_idx: int,
        item_id: int,
        *,
        grant_binding: "object | None" = None,
    ) -> int:
        """Durably record an intent to deliver the one supported AP item.

        Returns the new delivery_id. The caller commits the intent before any game mutation, so a crash leaves a
        recoverable record. Recording delivers nothing and is not grant authority.

        Every precondition is checked inside one ``BEGIN IMMEDIATE`` transaction, so racing connections serialize
        and at most one row is inserted. Each failure raises :class:`DeliveryError` and writes nothing:
        ``receipt_idx`` and ``item_id`` are strict ints, the journal has a bound identity, a receipt with that
        item is recorded at ``receipt_idx``, no earlier delivery row exists for it in any state, and no delivery
        anywhere is unresolved (``INTENT``) or ``AMBIGUOUS``.

        ``grant_binding``, when given, must be a :class:`bridge.grant_binding.GrantBinding` and is stored in the
        same row and transaction. It must match the live receipt, the bound identity (including the advisory
        ``save_attestation``) and the fixed grant descriptor, and :func:`init_grant_binding` must have been
        called; otherwise :class:`GrantBindingStateError` is raised. The binding is re-validated on read by
        :meth:`read_validated_grant_for_publication`.
        """
        receipt_idx = _require_sqlite_index(receipt_idx, name="receipt_idx")
        if not is_strict_int(item_id):
            raise DeliveryError(
                f"item_id must be a non-bool int, got {item_id!r} "
                f"({type(item_id).__name__})"
            )
        # Only grant-bound deliveries may use the second supported item.
        from .grant_descriptors import is_supported_grant_item
        if grant_binding is not None:
            item_ok = is_supported_grant_item(item_id)
        else:
            item_ok = item_id == SUPPORTED_DELIVERY_ITEM_ID
        if not item_ok:
            raise DeliveryError(
                f"unsupported delivery item_id {item_id}; this journal only "
                f"records intents for AP item {SUPPORTED_DELIVERY_ITEM_ID}"
            )
        # Fast reject before the write lock; the identity row is immutable once bound.
        if self.get_identity() is None:
            raise DeliveryError(
                "cannot record a delivery intent: journal has no bound identity"
            )

        # Shape check before the write lock; the drift check against receipt and identity runs under the lock.
        bound = self._coerce_grant_binding(grant_binding, receipt_idx)
        if bound is not None and not self._has_grant_binding:
            raise GrantBindingStateError(
                "cannot store a grant binding: this journal's deliveries table has "
                "no grant-binding columns; call init_grant_binding(journal) first "
                "(binding is never silently dropped)"
            )

        now = time.time()
        with self._transaction():
            # Read inside BEGIN IMMEDIATE so a concurrent writer cannot change it before the insert.
            receipt = self._conn.execute(
                "SELECT item_id, location_id, sender_player, flags "
                "FROM receipts WHERE idx = ?",
                (receipt_idx,),
            ).fetchone()
            if receipt is None:
                raise DeliveryError(
                    f"no recorded receipt at index {receipt_idx}; refusing to "
                    "record a delivery intent without a matching receipt"
                )
            stored_item = receipt["item_id"]
            if type(stored_item) is not int or stored_item != item_id:
                raise DeliveryError(
                    f"receipt at index {receipt_idx} holds item "
                    f"{stored_item!r}, not the requested integer {item_id}; "
                    "refusing to record a mismatched delivery intent"
                )

            # Any prior row for this receipt forbids a new intent, whatever its outcome (no auto-retry).
            prior = self._conn.execute(
                "SELECT state FROM deliveries WHERE receipt_idx = ? LIMIT 1",
                (receipt_idx,),
            ).fetchone()
            redeliver_of = None
            if prior is not None:
                # Save tracking allows one re-delivery of a DELIVERED row marked 'redeliver' (lost unsaved).
                redeliver_of = self._redelivery_claim_locked(receipt_idx)
            if prior is not None and redeliver_of is None:
                prior_state = self._classify_delivery_state(prior["state"])
                raise DeliveryError(
                    f"a delivery intent already exists for receipt "
                    f"{receipt_idx} (state={prior_state.value}); refusing to "
                    "record a second intent for the same receipt"
                )

            # An unresolved (INTENT) or AMBIGUOUS delivery anywhere blocks all new intents; a corrupt state
            # fails closed in _classify_delivery_state.
            for row in self._conn.execute(
                "SELECT state FROM deliveries "
                "WHERE state NOT IN (?, ?)",
                (DeliveryState.DELIVERED.value, DeliveryState.FAILED.value),
            ):
                blocking = self._classify_delivery_state(row["state"])
                raise DeliveryError(
                    f"journal has a delivery in state {blocking.value}; refusing "
                    "to record a new intent until it is resolved (fail closed)"
                )

            if bound is None:
                cur = self._conn.execute(
                    "INSERT INTO deliveries "
                    "(receipt_idx, item_id, state, intent_at) "
                    "VALUES (?, ?, ?, ?)",
                    (receipt_idx, item_id, DeliveryState.INTENT.value, now),
                )
                return self._finish_intent_locked(int(cur.lastrowid), redeliver_of, now)

            # Re-verify the binding under the lock, then insert INTENT and binding in one row.
            self._verify_binding_matches_live_locked(bound, receipt, receipt_idx)
            cur = self._conn.execute(
                "INSERT INTO deliveries ("
                " receipt_idx, item_id, state, intent_at,"
                " grant_bound,"
                " gb_receipt_item_id, gb_receipt_location_id,"
                " gb_receipt_sender_player, gb_receipt_flags,"
                " gb_identity_schema_version, gb_identity_game, gb_identity_seed,"
                " gb_identity_team, gb_identity_slot, gb_identity_save_attestation,"
                " gb_operator_attestation, gb_run_token, gb_seed, gb_team, gb_slot,"
                " gb_exe_sha256, gb_loader_sha256, gb_code_pointer_hex,"
                " gb_operator_authorization_ref,"
                " gb_descriptor_segment, gb_binding_segment"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_idx,
                    item_id,
                    DeliveryState.INTENT.value,
                    now,
                    1,
                    bound.snapshot.item_id,
                    bound.snapshot.location_id,
                    bound.snapshot.sender_player,
                    bound.snapshot.flags,
                    bound.snapshot.schema_version,
                    bound.snapshot.game,
                    bound.snapshot.seed,
                    bound.snapshot.team,
                    bound.snapshot.slot,
                    bound.snapshot.save_attestation,
                    bound.attempt_binding.operator_attestation,
                    bound.attempt_binding.run_token,
                    bound.attempt_binding.seed,
                    bound.attempt_binding.team,
                    bound.attempt_binding.slot,
                    bound.attempt_binding.exe_sha256,
                    bound.attempt_binding.loader_sha256,
                    bound.attempt_binding.code_pointer_hex,
                    bound.operator_authorization_ref,
                    bound.descriptor.binding_segment(),
                    bound.binding_segment(),
                ),
            )
            return self._finish_intent_locked(int(cur.lastrowid), redeliver_of, now)

    # -- optional grant binding helpers --

    @staticmethod
    def _coerce_grant_binding(grant_binding: object, receipt_idx: int) -> object | None:
        """Re-validate the optional binding and return it, or None for an unbound intent.

        The value must be a :class:`bridge.grant_binding.GrantBinding` for ``receipt_idx``. It is re-run through
        :func:`bridge.grant_binding.validate_grant_binding`, so a binding built directly through the dataclass
        constructor cannot commit an invalid ``grant_bound`` INTENT (which would spend the receipt one-shot). The
        returned value is the rebuilt, validated binding. No database access happens here.
        """
        if grant_binding is None:
            return None
        from .grant_binding import (  # lazy: grant_binding -> receipt_snapshot -> journal
            GrantBinding,
            GrantBindingError,
            validate_grant_binding,
        )

        if not isinstance(grant_binding, GrantBinding):
            raise GrantBindingStateError(
                "grant_binding must be a bridge.grant_binding.GrantBinding, got "
                f"{type(grant_binding).__name__}"
            )
        # Validate before touching nested attributes: a directly constructed GrantBinding may hold None, an
        # arbitrary object, a bool or a float, and must fail as GrantBindingStateError, not AttributeError.
        try:
            bound = validate_grant_binding(grant_binding)
        except GrantBindingError as exc:
            raise GrantBindingStateError(
                f"grant_binding failed canonical validation: {exc}"
            ) from exc
        if bound.snapshot.receipt_idx != receipt_idx:
            raise GrantBindingStateError(
                "grant_binding.snapshot.receipt_idx "
                f"{bound.snapshot.receipt_idx} does not match the intent's "
                f"receipt_idx {receipt_idx}; a binding may only name its own receipt"
            )
        return bound

    def _verify_binding_matches_live_locked(
        self, bound: object, receipt_row: sqlite3.Row, receipt_idx: int
    ) -> None:
        """Raise :class:`GrantBindingStateError` unless ``bound`` matches the live receipt and bound identity.

        Run under the write lock. The extension must be present, the receipt tuple and identity (including the
        advisory attestation) must equal the live ones, and the descriptor must be the fixed grant descriptor.
        """
        if not self._has_grant_binding:
            raise GrantBindingStateError(
                "cannot store a grant binding: this journal's deliveries table has "
                "no grant-binding columns; call init_grant_binding(journal) first "
                "(binding is never silently dropped)"
            )
        snap = bound.snapshot  # type: ignore[attr-defined]
        live = (
            receipt_row["item_id"],
            receipt_row["location_id"],
            receipt_row["sender_player"],
            receipt_row["flags"],
        )
        if (snap.item_id, snap.location_id, snap.sender_player, snap.flags) != live:
            raise GrantBindingStateError(
                "grant_binding receipt tuple does not match the live receipt at "
                f"index {receipt_idx}; refusing (binding/receipt drift)"
            )
        current = self.get_identity()
        if current is None:
            raise GrantBindingStateError(
                "cannot store a grant binding: journal has no bound identity"
            )
        if snap.identity() != current:
            raise GrantBindingStateError(
                "grant_binding identity does not match the journal's current bound "
                "identity (schema/game/seed/team/slot or advisory attestation "
                "differs); refusing (binding/identity drift)"
            )
        from .grant_descriptors import grant_descriptor_for_item  # lazy

        if bound.descriptor != grant_descriptor_for_item(bound.snapshot.item_id):  # type: ignore[attr-defined]
            raise GrantBindingStateError(
                "grant_binding descriptor is not the fixed grant descriptor; refusing"
            )

    def resolve_delivery(
        self, delivery_id: int, state: DeliveryState, detail: str | None = None
    ) -> None:
        """Transition one existing ``INTENT`` row to a terminal state, once.

        An unknown id, a row that is not in ``INTENT`` (terminal states are never overwritten) or a corrupt
        state raises :class:`DeliveryError` and changes nothing.
        """
        if not isinstance(state, DeliveryState) or state not in (
            DeliveryState.DELIVERED,
            DeliveryState.FAILED,
            DeliveryState.AMBIGUOUS,
        ):
            raise DeliveryError(f"cannot resolve delivery to {state!r}")
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        if detail is not None and not isinstance(detail, str):
            raise DeliveryError(
                f"detail must be a string or None, got {detail!r} "
                f"({type(detail).__name__})"
            )
        with self._transaction():
            row = self._conn.execute(
                "SELECT state FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise DeliveryError(
                    f"no delivery with id {delivery_id}; refusing to resolve an "
                    "unknown delivery"
                )
            current = self._classify_delivery_state(row["state"])
            if current is not DeliveryState.INTENT:
                raise DeliveryError(
                    f"delivery {delivery_id} is already terminal "
                    f"(state={current.value}); refusing to overwrite it"
                )
            self._conn.execute(
                "UPDATE deliveries SET state = ?, resolved_at = ?, detail = ? "
                "WHERE delivery_id = ? AND state = ?",
                (
                    state.value,
                    time.time(),
                    detail,
                    delivery_id,
                    DeliveryState.INTENT.value,
                ),
            )

    def operator_resolve_delivery(
        self,
        delivery_id: int,
        state: DeliveryState,
        *,
        evidence: str,
        operator_ref: str,
    ) -> dict[str, object]:
        """Operator resolution of one ``AMBIGUOUS`` or ``INTENT`` row to DELIVERED or FAILED.

        In one transaction, updates that row (guarded on its previous state) and appends a ``quarantine`` audit
        record (kind ``operator_resolved_delivery``) with who, why and the previous state. Any other state or a
        missing row raises :class:`DeliveryError`. Returns the audit dict.
        """
        if state not in (DeliveryState.DELIVERED, DeliveryState.FAILED):
            raise DeliveryError(f"operator resolution target must be delivered/failed, got {state!r}")
        delivery_id = _require_sqlite_index(delivery_id, name="delivery_id")
        for name, val in (("evidence", evidence), ("operator_ref", operator_ref)):
            if not isinstance(val, str) or not val.strip():
                raise DeliveryError(f"{name} must be a non-empty string")
        now = time.time()
        with self._transaction():
            row = self._conn.execute(
                "SELECT state, receipt_idx, item_id, detail FROM deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise DeliveryError(f"no delivery with id {delivery_id}")
            prev = self._classify_delivery_state(row["state"])
            if prev not in (DeliveryState.AMBIGUOUS, DeliveryState.INTENT):
                raise DeliveryError(
                    f"delivery {delivery_id} is {prev.value}; only ambiguous/intent can be operator-resolved"
                )
            audit = {
                "delivery_id": delivery_id,
                "receipt_idx": int(row["receipt_idx"]),
                "previous_state": prev.value,
                "previous_detail": row["detail"],
                "new_state": state.value,
                "evidence": evidence,
                "operator_ref": operator_ref,
                "resolved_at": now,
            }
            cur = self._conn.execute(
                "UPDATE deliveries SET state = ?, resolved_at = ?, detail = ? "
                "WHERE delivery_id = ? AND state = ?",
                (state.value, now, f"operator_resolved: {evidence} [{operator_ref}]",
                 delivery_id, prev.value),
            )
            if cur.rowcount != 1:
                raise DeliveryError("row changed concurrently; nothing resolved")
            self._conn.execute(
                "INSERT INTO quarantine (kind, detail, logged_at) VALUES (?, ?, ?)",
                ("operator_resolved_delivery", json.dumps(audit, sort_keys=True), now),
            )
            return audit

    def mark_unresolved_deliveries_ambiguous(self) -> int:
        """Mark every delivery still in INTENT as ambiguous; return the count.

        Call once on startup, before considering any new delivery.
        """
        now = time.time()
        with self._transaction():
            cur = self._conn.execute(
                "UPDATE deliveries SET state = ?, resolved_at = ?, "
                "detail = COALESCE(detail, 'unresolved at startup') "
                "WHERE state = ?",
                (DeliveryState.AMBIGUOUS.value, now, DeliveryState.INTENT.value),
            )
            return cur.rowcount

    def delivery_state(self, delivery_id: int) -> DeliveryState | None:
        row = self._conn.execute(
            "SELECT state FROM deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
        return None if row is None else DeliveryState(row["state"])

    def has_blocking_ambiguous_delivery(self) -> bool:
        """True if any delivery is ambiguous (which blocks further retries)."""
        row = self._conn.execute(
            "SELECT 1 FROM deliveries WHERE state = ? LIMIT 1",
            (DeliveryState.AMBIGUOUS.value,),
        ).fetchone()
        return row is not None
