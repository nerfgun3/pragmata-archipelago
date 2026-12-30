"""Immutable delivery-grant binding for the Journal's delivery-intent row.

:class:`GrantBinding` is a value type with a canonical length-framed segment and a strict, fail-closed validator.
:meth:`bridge.journal.Journal.record_delivery_intent` stores it in the same row and transaction as the ``INTENT``,
so a publisher has one immutable, re-validatable record of what was prepared. It composes a ``ReceiptSnapshot``,
an ``AttemptBinding`` (with the full run-token envelope), the fixed ``GRANT_DESCRIPTOR`` and one extra field,
``operator_authorization_ref``, which is framed apart from the operator's own assertion. It is preparation
evidence only: ``is_native_authority`` and ``authorizes_native_publication`` are always ``False``. Pure local
value construction and validation; no game, save, server or AP access.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import AP_GAME, SCHEMA_VERSION
from .allocation_attempts import AttemptBinding, BindingError
from .journal import Identity, SUPPORTED_DELIVERY_ITEM_ID
from .grant_descriptors import (
    GRANT_DESCRIPTOR, GrantDescriptor, GrantSchemaError, grant_descriptor_for_item,
    is_supported_grant_item,
)
# The single source of truth for whether a ``run_token`` is a canonical envelope.
from .run_envelope import parse_run_envelope
from .receipt_snapshot import ReceiptBindingError, ReceiptSnapshot, framed_field
from .snapshot_checks import is_strict_int

__all__ = [
    "GRANT_BINDING_PURPOSE",
    "GRANT_BINDING_SCHEME",
    "GrantBindingError",
    "GrantBinding",
    "build_grant_binding",
    "validate_grant_binding",
    "validate_grant_binding_segment",
]


# Purpose tag of the binding domain. It differs byte for byte from the transport's and the ledger's purposes, so
# a value produced here is never read as consent for either.
GRANT_BINDING_PURPOSE = "pragmata.delivery_grant_binding.v1"

# Scheme tag that prefixes the canonical segment; every field is length-prefixed via framed_field, so no content
# can shift a frame boundary.
GRANT_BINDING_SCHEME = "pragmata.grantbind.v1"

# Bound on the authorization reference (an identifier, not a document); mirrors the ledger binding bound.
_AUTH_REF_MIN_LEN = 1
_AUTH_REF_MAX_LEN = 4096

# Bounds for the snapshot string fields (game, seed, slot, attestation); same as the ledger binding bounds.
_SNAP_STR_MIN_LEN = 1
_SNAP_STR_MAX_LEN = 4096

# SQLite stores signed 64-bit integers; a snapshot int outside this range cannot round-trip to the durable row, so
# it is refused rather than truncated.
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1


class GrantBindingError(ReceiptBindingError):
    """A grant binding is missing, mistyped, malformed or carries a wrong descriptor.

    Subclasses :class:`bridge.receipt_snapshot.ReceiptBindingError` (a ``JournalError``), so callers that catch
    the journal or receipt base keep working.
    """


@dataclass(frozen=True)
class GrantBinding:
    """An immutable delivery-grant binding composed from the canonical primitives.

    Construct it with :func:`build_grant_binding` (which validates) rather than directly. Fields: ``snapshot``
    (the recorded receipt tuple plus the bound identity, including the advisory ``save_attestation``, which is
    part of the binding here although ``Identity.key_tuple`` excludes it, so a changed attestation at re-read is a
    refusal); ``attempt_binding`` (operator assertion plus run, runner and build identity); ``descriptor`` (the
    fixed :data:`GRANT_DESCRIPTOR`); ``operator_authorization_ref`` (a reference to an out-of-band record, not
    authority).
    """

    snapshot: ReceiptSnapshot
    attempt_binding: AttemptBinding
    operator_authorization_ref: str
    descriptor: GrantDescriptor = GRANT_DESCRIPTOR

    # Fixed to False; no code path sets either to True.
    is_native_authority: bool = False
    authorizes_native_publication: bool = False

    @property
    def receipt_idx(self) -> int:
        return self.snapshot.receipt_idx

    @property
    def operator_assertion(self) -> str:
        """The operator's own assertion (from the run/build binding).

        Distinct from :attr:`operator_authorization_ref`, which points at a separate authorization record.
        """
        return self.attempt_binding.operator_attestation

    def identity(self) -> Identity:
        """The complete bound AP identity this binding carries."""
        return self.snapshot.identity()

    def binding_segment(self) -> str:
        """The canonical, length-framed, injective encoding of the whole binding.

        Built from the snapshot segment, the descriptor segment, the run/build binding fields, the authorization
        reference and the purpose tag. It is stored durably and re-derived on read to detect drift or tampering.
        """
        parts = [
            GRANT_BINDING_SCHEME,
            framed_field("purpose", GRANT_BINDING_PURPOSE),
            framed_field("snap", self.snapshot.binding_segment()),
            framed_field("desc", self.descriptor.binding_segment()),
            # The run/build binding fields, in a fixed order.
            f"|nbind={len(_BINDING_ORDER)}",
        ]
        for name in _BINDING_ORDER:
            parts.append(framed_field(name, getattr(self.attempt_binding, name)))
        # Framed apart from ``operator_attestation`` (one of the binding fields above).
        parts.append(framed_field("authref", self.operator_authorization_ref))
        return "".join(parts)


# The run/build binding fields in canonical order. ``operator_attestation`` is one of them; the authorization
# reference is framed separately.
_BINDING_ORDER: tuple[str, ...] = (
    "operator_attestation",
    "run_token",
    "seed",
    "team",
    "slot",
    "exe_sha256",
    "loader_sha256",
    "code_pointer_hex",
)


def _require_plain_int(value: Any, *, name: str, nonnegative: bool = False) -> int:
    """Return ``value`` as a strict, SQLite-range, non-bool int, or fail closed.

    A ``bool`` or integral ``float`` is refused because it compares equal to an int and would poison a snapshot
    that is framed, persisted and read back. With ``nonnegative`` set (receipt index, team), a negative value is
    refused.
    """
    if not is_strict_int(value):
        raise GrantBindingError(
            f"snapshot.{name} must be a non-bool int, got {value!r} "
            f"({type(value).__name__})"
        )
    if nonnegative and value < 0:
        raise GrantBindingError(f"snapshot.{name} must be >= 0, got {value}")
    if value < _SQLITE_INT_MIN or value > _SQLITE_INT_MAX:
        raise GrantBindingError(
            f"snapshot.{name} must fit in SQLite's signed 64-bit range, got {value}"
        )
    return value


def _require_snap_str(value: Any, *, name: str) -> str:
    """Return ``value`` as a bounded, non-empty, non-bool string, or fail closed."""
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantBindingError(
            f"snapshot.{name} must be a string, got {type(value).__name__}"
        )
    if len(value) < _SNAP_STR_MIN_LEN:
        raise GrantBindingError(f"snapshot.{name} must be non-empty")
    if len(value) > _SNAP_STR_MAX_LEN:
        raise GrantBindingError(f"snapshot.{name} exceeds {_SNAP_STR_MAX_LEN} chars")
    return value


def _validate_snapshot(snapshot: Any) -> ReceiptSnapshot:
    """Strict type, domain and bounds check for every snapshot field; returns ``snapshot`` unchanged.

    ``ReceiptSnapshot`` has no ``__post_init__`` validation, so a direct constructor can set a wrong type or value
    (``receipt_idx=False``, ``flags=0.0``, a foreign ``game``, an empty ``seed``) that would pass the journal's
    tuple-equality drift checks. This gate runs on every snapshot, built or reconstructed. It requires a
    ``ReceiptSnapshot``, a supported ``item_id``, the current ``SCHEMA_VERSION`` and ``AP_GAME``, non-negative
    ``receipt_idx`` and ``team``, plain ints for the rest, bounded non-empty ``seed`` and ``slot`` and a
    ``save_attestation`` that is ``None`` or a bounded non-empty string. Raises :class:`GrantBindingError`.
    """
    if not isinstance(snapshot, ReceiptSnapshot):
        raise GrantBindingError(
            f"snapshot must be a ReceiptSnapshot, got {type(snapshot).__name__}"
        )
    _require_plain_int(snapshot.receipt_idx, name="receipt_idx", nonnegative=True)
    item_id = _require_plain_int(snapshot.item_id, name="item_id")
    if not is_supported_grant_item(item_id):
        raise GrantBindingError(
            f"snapshot.item_id must be exactly {SUPPORTED_DELIVERY_ITEM_ID} (the one "
            f"supported AP item), got {item_id}; refusing a variant item (fail closed)"
        )
    _require_plain_int(snapshot.location_id, name="location_id")
    _require_plain_int(snapshot.sender_player, name="sender_player")
    _require_plain_int(snapshot.flags, name="flags")
    schema_version = _require_plain_int(snapshot.schema_version, name="schema_version")
    if schema_version != SCHEMA_VERSION:
        raise GrantBindingError(
            f"snapshot.schema_version must be {SCHEMA_VERSION}, got {schema_version}; "
            "refusing a foreign/legacy schema (fail closed)"
        )
    _require_plain_int(snapshot.team, name="team", nonnegative=True)
    game = _require_snap_str(snapshot.game, name="game")
    if game != AP_GAME:
        raise GrantBindingError(
            f"snapshot.game must be exactly {AP_GAME!r}, got {game!r}; refusing a "
            "foreign game (fail closed)"
        )
    _require_snap_str(snapshot.seed, name="seed")
    _require_snap_str(snapshot.slot, name="slot")
    if snapshot.save_attestation is not None:
        _require_snap_str(snapshot.save_attestation, name="save_attestation")
    return snapshot


def _validate_descriptor(descriptor: Any) -> GrantDescriptor:
    """Refuse unless ``descriptor`` is the fixed :class:`GrantDescriptor`.

    The type check runs before any attribute access, so a foreign object gives a clean refusal instead of an
    :class:`AttributeError` inside the ingestion transaction. Returns the validated descriptor.
    """
    if not isinstance(descriptor, GrantDescriptor):
        raise GrantBindingError(
            f"descriptor must be a GrantDescriptor, got {type(descriptor).__name__}"
        )
    try:
        return GrantDescriptor.validate_record(descriptor.to_record(), "grant binding")
    except GrantSchemaError as exc:
        raise GrantBindingError(str(exc)) from exc


def _validate_auth_ref(value: Any) -> str:
    """Return ``value`` as a bounded, non-empty, non-bool string, or fail closed."""
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantBindingError(
            "operator_authorization_ref must be a string, got "
            f"{type(value).__name__}"
        )
    if len(value) < _AUTH_REF_MIN_LEN:
        raise GrantBindingError("operator_authorization_ref must be non-empty")
    if len(value) > _AUTH_REF_MAX_LEN:
        raise GrantBindingError(
            f"operator_authorization_ref exceeds {_AUTH_REF_MAX_LEN} chars"
        )
    return value


def _validate_run_token_envelope(attempt_binding: AttemptBinding) -> None:
    """Refuse unless ``attempt_binding.run_token`` is a canonical run-token envelope.

    ``AttemptBinding.validate()`` only proves a bounded non-empty string. Nothing later derives a key from the
    token, so the envelope must be enforced here. Uses the same complete parse as the rehearsal path.
    """
    if parse_run_envelope(attempt_binding.run_token) is None:
        raise GrantBindingError(
            "attempt_binding.run_token is not a canonical run-token envelope "
            "(pragmata.runenv.v2 ...); a delivery-grant binding must carry the FULL "
            "current run_token envelope, never a bare/foreign string (fail closed)"
        )


def _verify_attempt_identity_matches_snapshot(
    snapshot: ReceiptSnapshot, attempt_binding: AttemptBinding
) -> None:
    """Refuse unless the attempt's seed, team and slot equal the snapshot identity's.

    ``team`` is an ``int`` on the snapshot and a ``str`` on the ``AttemptBinding``, so it is compared as text.
    """
    mismatches = []
    if attempt_binding.seed != snapshot.seed:
        mismatches.append(
            f"seed (attempt={attempt_binding.seed!r} snapshot={snapshot.seed!r})"
        )
    if attempt_binding.team != str(snapshot.team):
        mismatches.append(
            f"team (attempt={attempt_binding.team!r} snapshot={snapshot.team!r})"
        )
    if attempt_binding.slot != snapshot.slot:
        mismatches.append(
            f"slot (attempt={attempt_binding.slot!r} snapshot={snapshot.slot!r})"
        )
    if mismatches:
        raise GrantBindingError(
            "attempt_binding identity contradicts the snapshot identity: "
            + ", ".join(mismatches)
            + "; refusing an internally-inconsistent binding (fail closed)"
        )


def build_grant_binding(
    snapshot: ReceiptSnapshot,
    attempt_binding: AttemptBinding,
    *,
    operator_authorization_ref: str,
) -> GrantBinding:
    """Validate the parts and return an immutable :class:`GrantBinding`.

    The single validation gate: every binding stored durably or returned from a validated read is produced here.
    It requires a valid snapshot (see :func:`_validate_snapshot`), a valid ``AttemptBinding`` whose ``run_token``
    is a canonical envelope, attempt ``seed``/``team``/``slot`` equal to the snapshot identity's, and a bounded
    non-empty ``operator_authorization_ref``. The descriptor is pinned to the one for the receipt item. Has no side
    effects.
    """
    snapshot = _validate_snapshot(snapshot)
    if not isinstance(attempt_binding, AttemptBinding):
        raise GrantBindingError(
            f"attempt_binding must be an AttemptBinding, got "
            f"{type(attempt_binding).__name__}"
        )
    try:
        attempt_binding = attempt_binding.validate()
    except BindingError as exc:
        raise GrantBindingError(str(exc)) from exc
    _validate_run_token_envelope(attempt_binding)
    _verify_attempt_identity_matches_snapshot(snapshot, attempt_binding)
    auth_ref = _validate_auth_ref(operator_authorization_ref)
    return GrantBinding(
        snapshot=snapshot,
        attempt_binding=attempt_binding,
        operator_authorization_ref=auth_ref,
        descriptor=grant_descriptor_for_item(snapshot.item_id),
    )


def validate_grant_binding(binding: Any) -> GrantBinding:
    """Fully re-validate an already constructed :class:`GrantBinding`; return a canonical one.

    The dataclass constructor validates nothing, so a binding built directly may carry an invalid
    ``AttemptBinding``, a bad authorization reference, a variant descriptor or a contradicting identity. This
    re-runs the whole validation through :func:`build_grant_binding` and returns a fresh binding, so the caller
    stores the validated value, never the input. Raises :class:`GrantBindingError`.
    """
    if not isinstance(binding, GrantBinding):
        raise GrantBindingError(
            f"binding must be a GrantBinding, got {type(binding).__name__}"
        )
    # A variant or non-descriptor passed to the constructor must be an explicit refusal, not silently replaced by
    # the pin in build_grant_binding.
    _validate_descriptor(binding.descriptor)
    snapshot = _validate_snapshot(binding.snapshot)
    if binding.descriptor != grant_descriptor_for_item(snapshot.item_id):
        raise GrantBindingError("descriptor does not match the committed receipt item")
    return build_grant_binding(
        binding.snapshot,
        binding.attempt_binding,
        operator_authorization_ref=binding.operator_authorization_ref,
    )


def validate_grant_binding_segment(segment: Any) -> str:
    """Return ``segment`` unchanged iff it is a string that starts with :data:`GRANT_BINDING_SCHEME`.

    A shape check for the durable reader; the full equality check against the re-derived segment is the reader's.
    """
    if isinstance(segment, bool) or not isinstance(segment, str):
        raise GrantBindingError(
            f"grant binding segment must be a string, got {type(segment).__name__}"
        )
    if not segment.startswith(GRANT_BINDING_SCHEME):
        raise GrantBindingError(
            "grant binding segment has a foreign/incorrect scheme prefix; refusing"
        )
    return segment
