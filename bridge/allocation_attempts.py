"""Value types for one native grant transport attempt.

``bridge.native_grant_transport`` claims one one-shot attempt per grant through a store (claim / get_attempt /
record_outcome; production: ``JournalTransportStore``). This module holds the types they exchange: the attempt
binding, the claim result and attempt record, and the write-once outcome.

A claim or outcome is local control-flow state only; it never authorizes a native call or proves a grant.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Mapping

__all__ = [
    "AttemptError",
    "BindingError",
    "ClaimConflict",
    "OutcomeError",
    "AttemptOutcome",
    "AttemptBinding",
    "ClaimResult",
    "AttemptRecord",
]

_BINDING_MIN_LEN = 1
_BINDING_MAX_LEN = 4096

# Required binding fields; only presence, type and length are checked.
_REQUIRED_BINDING_FIELDS: tuple[str, ...] = (
    "operator_attestation",
    "run_token",
    "seed",
    "team",
    "slot",
    "exe_sha256",
    "loader_sha256",
    "code_pointer_hex",
)


class AttemptOutcome(str, enum.Enum):
    """The separately persisted outcome of a claimed attempt.

    ``AMBIGUOUS`` is never written by a caller: it is how a claimed-but-unresolved attempt is reported on
    reopen. It is non-retryable.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    # Claimed but never resolved (crash, reset or timeout).
    AMBIGUOUS = "ambiguous"


# --- errors ---


class AttemptError(RuntimeError):
    """Base class for the attempt-type errors."""


class BindingError(AttemptError):
    """A binding is missing a required field, or a field is not a bounded primitive."""


class ClaimConflict(AttemptError):
    """The attempt key is already claimed (same or changed binding); the recorded claim is left untouched."""


class OutcomeError(AttemptError):
    """An outcome write is invalid (unknown key, bad outcome, already resolved)."""


# --- value types ---


@dataclass(frozen=True)
class AttemptBinding:
    """Immutable run, build and operator binding for one grant transport attempt.

    All fields are required, non-empty, length-bounded strings (see :meth:`validate`). A later re-claim is
    compared field by field; a changed field is a conflict.
    """

    operator_attestation: str
    run_token: str
    seed: str
    team: str
    slot: str
    exe_sha256: str
    loader_sha256: str
    code_pointer_hex: str

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> "AttemptBinding":
        """Build from a mapping with exactly the required fields; extra or missing keys raise BindingError."""
        if not isinstance(data, Mapping):
            raise BindingError(f"binding must be a mapping, got {type(data).__name__}")
        keys = set(data.keys())
        required = set(_REQUIRED_BINDING_FIELDS)
        missing = required - keys
        if missing:
            raise BindingError(
                "binding missing required field(s): "
                + ", ".join(sorted(missing))
            )
        extra = keys - required
        if extra:
            raise BindingError(
                "binding has unexpected field(s): " + ", ".join(sorted(extra))
            )
        return cls(**{k: data[k] for k in _REQUIRED_BINDING_FIELDS})

    def validate(self) -> "AttemptBinding":
        """Return self if every field is a bounded non-empty string, else raise BindingError."""
        for field in _REQUIRED_BINDING_FIELDS:
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, str):
                raise BindingError(
                    f"binding field {field!r} must be a string, got "
                    f"{type(value).__name__}"
                )
            if len(value) < _BINDING_MIN_LEN:
                raise BindingError(f"binding field {field!r} must be non-empty")
            if len(value) > _BINDING_MAX_LEN:
                raise BindingError(
                    f"binding field {field!r} exceeds {_BINDING_MAX_LEN} chars"
                )
        return self

    def as_row(self) -> tuple[str, ...]:
        return tuple(getattr(self, f) for f in _REQUIRED_BINDING_FIELDS)

    def differs_from(self, other: "AttemptBinding") -> bool:
        """True if any required field differs."""
        return self.as_row() != other.as_row()


@dataclass(frozen=True)
class ClaimResult:
    """The result of a :meth:`GrantAttemptStore.claim` call.

    ``claimed`` is true only for the connection that won the exclusive claim; every other path raises.
    ``authorizing`` is always ``False``: a claim is not consent, a server ack or a grant.
    """

    attempt_key: str
    claimed: bool
    claimed_at: float
    binding: AttemptBinding

    authorizing: bool = False

    @property
    def non_authorizing(self) -> bool:
        """Always ``False``: a claim never authorizes a real action."""
        return not self.authorizing


@dataclass(frozen=True)
class AttemptRecord:
    """A full snapshot of one attempt row (claim plus the separate outcome, if any)."""

    attempt_key: str
    binding: AttemptBinding
    chosen: bool
    claimed_at: float
    outcome: AttemptOutcome | None
    resolved_at: float | None
    outcome_detail: str | None

    @property
    def is_claimed(self) -> bool:
        return True  # an AttemptRecord only exists for a claimed key

    @property
    def is_resolved(self) -> bool:
        return self.outcome is not None

    @property
    def is_unfinished(self) -> bool:
        """Claimed but no outcome recorded yet."""
        return self.outcome is None

    @property
    def is_ambiguous_nonretryable(self) -> bool:
        """Claimed-but-unfinished or reconciled ambiguous; either way there is no API to re-arm it."""
        return self.outcome is None or self.outcome is AttemptOutcome.AMBIGUOUS

    @property
    def represents_grant_success(self) -> bool:
        """Always ``False``: a completed outcome is not a grant or a save write."""
        return False

    @property
    def authorizing(self) -> bool:
        """Always ``False``: the record never authorizes a real action."""
        return False
