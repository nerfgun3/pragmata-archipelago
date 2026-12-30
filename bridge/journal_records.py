"""Shared journal types: exceptions, state enums, dataclasses and the SQLite index guard.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from .reward_contract import CANDIDATE_AP_ITEM_ID
from .snapshot_checks import is_strict_int


# The AP item id an unbound delivery intent may be recorded for (one source of truth in reward_contract).
SUPPORTED_DELIVERY_ITEM_ID = CANDIDATE_AP_ITEM_ID

# SQLite integers are signed 64-bit; a larger Python int cannot round-trip and is refused.
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1


class JournalError(RuntimeError):
    """Base class for journal errors."""


class IdentityConflict(JournalError):
    """Raised when a connection identity contradicts the bound identity."""


class ReceiptConflict(JournalError):
    """Raised when an index already holds a different item (fail closed)."""


class DeliveryError(JournalError):
    """Raised when a delivery-intent precondition fails; the ``deliveries`` table is left unchanged."""


class AcceptedEventConflict(JournalError):
    """Raised when an event_key already maps to a different location (the same pair is an idempotent replay)."""


class GrantBindingStateError(DeliveryError):
    """Raised when the grant-binding extension is misused or a binding is bad.

    Covers columns requested before :func:`init_grant_binding`, a legacy, null, corrupt or tampered binding,
    drift from the live receipt or identity, and a delivery row not in ``INTENT``. The table is left unchanged.
    """


class CheckState(str, enum.Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"


class DeliveryState(str, enum.Enum):
    INTENT = "intent"
    DELIVERED = "delivered"
    FAILED = "failed"
    # Intent left unresolved across a crash, reset or timeout. Blocks retries.
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class Identity:
    """The experiment identity bound to a journal.

    ``save_attestation`` is an advisory, user-supplied token naming the loaded save, used when the game cannot
    report the save identity. The caller re-arms it after a load or restart; the journal only stores it.
    """

    schema_version: int
    game: str
    seed: str
    team: int
    slot: str
    save_attestation: str | None = None

    def key_tuple(self) -> tuple[int, str, str, int, str]:
        """The subset that must be stable for the journal to stay bound.

        The save attestation is excluded: it may be re-armed between runs without rebinding the journal.
        """
        return (self.schema_version, self.game, self.seed, self.team, self.slot)


@dataclass(frozen=True)
class Receipt:
    """A single received item at a specific server list index."""

    index: int
    item_id: int
    location_id: int
    sender_player: int
    flags: int
    received_at: float


@dataclass(frozen=True)
class AcceptedEvent:
    """A gated in-game acquisition event accepted and bound to one AP check."""

    event_key: str
    location_id: int
    item_id: int | None
    detail: str | None
    accepted_at: float
    # Acquisition binding captured at accept time. ``None`` is a legacy acceptance with no durable authority:
    # a live reconnect must refuse to resend it.
    acq_binding: str | None = None


@dataclass(frozen=True)
class ValidatedGrant:
    """Preparation evidence returned by :meth:`Journal.read_validated_grant_for_publication`.

    The delivery row's grant binding passed every check and still matches the live receipt and identity.
    ``is_native_authority`` and ``authorizes_native_publication`` are always ``False``: a publisher still needs
    separate authorization. ``operator_authorization_ref`` points at an out-of-band record and authorizes nothing
    by itself.
    """

    delivery_id: int
    receipt_idx: int
    # The validated bridge.grant_binding.GrantBinding; typed as object to avoid an import cycle.
    binding: "object"
    operator_authorization_ref: str
    operator_assertion: str
    is_native_authority: bool = False
    authorizes_native_publication: bool = False

    @property
    def preparation_only(self) -> bool:
        """Always ``True``: a validated grant is preparation, not authority."""
        return not self.authorizes_native_publication


def _require_sqlite_index(value: object, *, name: str) -> int:
    """Return ``value`` as a non-negative, SQLite-range ``int`` or raise :class:`DeliveryError`.

    ``bool`` and floats are rejected so ``True`` never becomes index 1 and nothing is silently coerced.
    """
    if not is_strict_int(value):
        raise DeliveryError(
            f"{name} must be a non-bool int, got {value!r} ({type(value).__name__})"
        )
    if value < 0:
        raise DeliveryError(f"{name} must be >= 0, got {value}")
    if value > _SQLITE_INT_MAX:
        raise DeliveryError(
            f"{name} must fit in SQLite's signed 64-bit range, got {value}"
        )
    return value


# --- typed-cell readers for the grant-binding columns ---
#
# SQLite cells can hold a type other than the declared one. The grant read path reads each cell through one of
# these and refuses a wrong type (``bool`` is not an int).
