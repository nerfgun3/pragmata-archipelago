"""One-shot direct-ID grant transport (Python side).

The Python half of the grant handoff whose Lua half is ``lua/delivery/item_delivery.lua``. It hands one fixed
grant descriptor, as data, to the Lua runner, which makes the single ``acquireInventoryItemMain`` call; nothing
here calls the game. Durable grant identity lives in the bridge Journal (``record_delivery_intent`` binds a grant,
``read_validated_grant_for_publication`` re-reads it); the store seam (claim / get_attempt / record_outcome)
tracks only the one-shot transport attempt. Publishing a native request needs ``GrantTransportMode.ARMED_NATIVE``
plus a ``NativeGrantAuthorization`` bound to the live session nonce, and the Lua runner has its own gate on top;
the default PREPARE mode never publishes one. An uncertain publish leaves the attempt spent: no replay, no
alternate signature. A transport outcome records transport facts only, never saved persistence or an AP receipt.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .allocation_attempts import (
    AttemptBinding,
    AttemptOutcome,
    AttemptRecord,
    ClaimConflict,
    ClaimResult,
    OutcomeError,
)
from .run_envelope import (
    RunnerHello, build_run_envelope, parse_run_envelope, run_token_binds_runner, utf8_length)
from .grant_descriptors import (
    GRANT_DESCRIPTOR,
    PublishCollision,
    GrantAttemptStore,
    GrantDescriptor,
    GrantSchemaError,
    SEQUENCE_MAX,
    SEQUENCE_MIN,
    exclusive_write_json,
    framed_tag,
    read_capped_json,
)
from .snapshot_checks import is_strict_int

__all__ = [
    "GrantTransportError",
    "GrantTransportSchemaError",
    "GrantTransportStateError",
    "GrantTransportPublishError",
    "GrantAuthorizationError",
    "GRANT_TRANSPORT_PURPOSE",
    "GRANT_REQUEST_ROLE",
    "GRANT_RESPONSE_ROLE",
    "GRANT_TRANSPORT_PROTOCOL_VERSION",
    "HELLO_FILENAME",
    "REQUEST_FILENAME",
    "RESPONSE_FILENAME",
    "SESSION_AUTH_FILENAME",
    "GrantTransportMode",
    "NATIVE_DISPOSITION_NONE",
    "NATIVE_DISPOSITION_AMBIGUOUS",
    "NATIVE_DISPOSITION_DELIVERED_IN_MEMORY",
    "native_disposition_for_response",
    "NativeGrantAuthorization",
    "NativeGrantRequest",
    "NativeGrantResponse",
    "NativeGrantTransportCoordinator",
    "JournalTransportStore",
    "grant_transport_key_binding_payload",
    "derive_grant_transport_key",
]


# protocol identity

# Purpose of this transport. It differs from the grant-binding tag (``pragmata.delivery_grant_binding.v1``) and
# the session purpose, so a record produced for one is never read as another.
GRANT_TRANSPORT_PURPOSE = "pragmata.direct_id_grant_transport.v1"

# The two roles of the exchange.
GRANT_REQUEST_ROLE = "direct_id_grant_request"
GRANT_RESPONSE_ROLE = "direct_id_grant_response"

# Record-schema version of this transport.
GRANT_TRANSPORT_PROTOCOL_VERSION = 1

# Mailbox filenames inside the transport directory; they differ from the dry mailbox's so the protocols never
# share a file. The runner writes the hello and the response, this coordinator writes the request.
HELLO_FILENAME = "grant_transport_hello.json"
REQUEST_FILENAME = "direct_id_grant_request.json"
RESPONSE_FILENAME = "direct_id_grant_response.json"
# Optional session-authorization file, byte-identical to the Lua runner's SESSION_AUTH_FILENAME. The runner's
# private gate decides first, so this file alone never causes a native call.
SESSION_AUTH_FILENAME = "direct_id_grant_session_auth.json"

# The session transport (N sequential grants in one Lua state) has its own purpose; see
# bridge/native_session_grant.py.
SESSION_GRANT_PURPOSE = "pragmata.direct_id_session_grant.v1"
_KNOWN_TRANSPORT_PURPOSES = (GRANT_TRANSPORT_PURPOSE, SESSION_GRANT_PURPOSE)

# Bounds on string fields (mirror the ledger binding bounds).
_FIELD_MIN_LEN = 1
_FIELD_MAX_LEN = 4096

# Upper bound on the Lua-echoed request-identity digest string.
_REQID_MAX_LEN = 32 * 1024

# Bounds on the session nonce the native authorization is bound to.
_NONCE_MIN_LEN = 1
_NONCE_MAX_LEN = 4096


# domain-separated scheme tags
# Each structure has its own tag, so a string framed for one is never re-read as another. Length prefixes count
# UTF-8 bytes (Lua ``#`` parity) via ``utf8_length`` / ``framed_tag``.
_KEYBIND_SCHEME = "pragmata.granttkey.v1"
_REQID_SCHEME = "pragmata.granttreqid.v1"
_ACK_SCHEME = "pragmata.granttack.v1"

# Key derivation scheme: a domain-separated SHA-256 over the purpose, the descriptor, the run envelope identity,
# the operator and build binding fields and the caller's label.
_DERIVEKEY_SCHEME = "pragmata.granttderivekey.v1"


# errors


class GrantTransportError(RuntimeError):
    """Base class for all native-grant transport-coordinator errors."""


class GrantTransportSchemaError(GrantTransportError):
    """A transport file failed strict validation (size, JSON, types, bounds)."""


class GrantTransportStateError(GrantTransportError):
    """A protocol-ordering or state invariant was violated.

    For example: claiming before a fresh hello, publishing before a claim, publishing a native request without
    authorization, reissuing a request, reusing a spent coordinator, or a response that does not match the request.
    """


class GrantTransportPublishError(GrantTransportError):
    """A publish failed or its result is ambiguous.

    The attempt is spent: the request is not reissued and there is no alternate signature.
    """


class GrantAuthorizationError(GrantTransportError):
    """The native-grant authorization is missing, malformed, dry, stale or for another session.

    Raised before anything is published.
    """


# The explicit, separate native-grant authorization.


@dataclass(frozen=True)
class NativeGrantAuthorization:
    """A caller-supplied attestation that the one-shot native grant request may be published this session.

    It is a shape and consistency record, not authentication or user consent: the session-nonce match only proves
    two caller-supplied strings are equal. It gates publication of the transport request only; the Lua runner's
    private gate must still allow the call, and ``is_native_authority`` is always ``False``.

    Fields: ``authorizes_native`` must be strict ``True``; ``purpose`` must be :data:`GRANT_TRANSPORT_PURPOSE`;
    ``session_nonce`` must equal the coordinator's session; ``grant_delivery_id``, ``run_token``, ``attempt_key``
    and ``sequence`` must equal the grant, run, derived transport key and request actually being published;
    ``not_valid_after`` is a finite POSIX deadline in seconds, bounded so a caller cannot mint a never-expiring
    authorization.
    """

    authorizes_native: bool
    purpose: str
    session_nonce: str
    grant_delivery_id: int
    run_token: str
    attempt_key: str
    sequence: int
    not_valid_after: float

    # Largest allowed span (seconds) from now to ``not_valid_after``, so an authorization cannot be effectively
    # unbounded.
    _MAX_WINDOW_SECONDS = 3600.0

    @property
    def is_native_authority(self) -> bool:
        """Always ``False``: arming publication does not mint native authority."""
        return False

    @classmethod
    def synthetic_for_tests(
        cls, session_nonce: str, *, grant_delivery_id: int = 0,
        run_token: str = "synthetic-run-token-not-an-envelope",
        attempt_key: str = "synthetic-attempt-key", sequence: int = 1,
        ttl_seconds: float = 300.0, now: Optional[float] = None,
    ) -> "NativeGrantAuthorization":
        """Build a clearly synthetic valid authorization for tests only.

        It lets the armed publication path run offline against a mocked runner. The binding kwargs default to
        placeholders; a consumption test must pass the real grant, run, key and sequence. ``not_valid_after`` is
        ``ttl_seconds`` from ``now`` (at most the window cap).
        """
        import time as _time

        base = _time.time() if now is None else float(now)
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise GrantAuthorizationError("ttl_seconds must be a positive finite number")
        if ttl > cls._MAX_WINDOW_SECONDS:
            raise GrantAuthorizationError(
                f"ttl_seconds exceeds the {cls._MAX_WINDOW_SECONDS}s window cap"
            )
        return cls(
            authorizes_native=True,
            purpose=GRANT_TRANSPORT_PURPOSE,
            session_nonce=session_nonce,
            grant_delivery_id=grant_delivery_id,
            run_token=run_token,
            attempt_key=attempt_key,
            sequence=sequence,
            not_valid_after=base + ttl,
        )

    def validate_for_session(
        self, session_nonce: str, *, purpose: str = GRANT_TRANSPORT_PURPOSE,
    ) -> "NativeGrantAuthorization":
        """Validate the session-only properties (shape, nonce, deadline).

        This is the construction-time check; the binding to the exact grant, run, key and request is checked at
        consumption by :meth:`validate_for_request`. A ``bool`` is never accepted as a string. Raises
        :class:`GrantAuthorizationError`.
        """
        if self.authorizes_native is not True:
            raise GrantAuthorizationError(
                "authorization does not assert native authority (authorizes_native "
                "must be strict True; a preparation record's False, or any non-True "
                "value, is refused)"
            )
        if isinstance(self.purpose, bool) or not isinstance(self.purpose, str):
            raise GrantAuthorizationError("authorization purpose must be a string")
        if self.purpose != purpose:
            raise GrantAuthorizationError(
                "authorization purpose does not match the one fixed grant transport "
                f"({purpose!r})"
            )
        _require_nonce(self.session_nonce, "authorization session_nonce")
        _require_nonce(session_nonce, "current session_nonce")
        if self.session_nonce != session_nonce:
            raise GrantAuthorizationError(
                "authorization session nonce does not match the coordinator's session "
                "(stale or foreign authorization)"
            )
        # Shape-check the binding fields and deadline now so an armed coordinator cannot be built with a malformed one.
        if not is_strict_int(self.grant_delivery_id):
            raise GrantAuthorizationError("authorization grant_delivery_id must be an int")
        if self.grant_delivery_id < 0:
            raise GrantAuthorizationError("authorization grant_delivery_id must be non-negative")
        _require_nonce(self.run_token, "authorization run_token")
        _require_nonce(self.attempt_key, "authorization attempt_key")
        if not is_strict_int(self.sequence):
            raise GrantAuthorizationError("authorization sequence must be an int")
        if self.sequence < SEQUENCE_MIN or self.sequence > SEQUENCE_MAX:
            raise GrantAuthorizationError(
                f"authorization sequence must be in [{SEQUENCE_MIN}, {SEQUENCE_MAX}]"
            )
        if isinstance(self.not_valid_after, bool) or not isinstance(
            self.not_valid_after, (int, float)
        ):
            raise GrantAuthorizationError("authorization not_valid_after must be a number")
        if not math.isfinite(self.not_valid_after) or self.not_valid_after <= 0:
            raise GrantAuthorizationError(
                "authorization not_valid_after must be a finite positive deadline"
            )
        return self

    def validate_for_request(
        self, *, session_nonce: str, grant_delivery_id: int, run_token: str,
        attempt_key: str, sequence: int, now: Optional[float] = None,
        purpose: str = GRANT_TRANSPORT_PURPOSE,
    ) -> "NativeGrantAuthorization":
        """Validate the authorization at the point of consumption (request publish).

        Re-runs :meth:`validate_for_session`, then requires exact equality to the grant, run, key and sequence being
        published and an unexpired deadline. Raises :class:`GrantAuthorizationError`; raising never publishes.
        """
        import time as _time

        self.validate_for_session(session_nonce, purpose=purpose)
        if self.grant_delivery_id != grant_delivery_id:
            raise GrantAuthorizationError(
                "authorization is not bound to this grant delivery id (bound to "
                f"{self.grant_delivery_id}, publishing {grant_delivery_id}); refusing"
            )
        if self.run_token != run_token:
            raise GrantAuthorizationError(
                "authorization run_token does not match the coordinator's committed "
                "run envelope; refusing (bound to a different run/attempt)"
            )
        if self.attempt_key != attempt_key:
            raise GrantAuthorizationError(
                "authorization attempt_key does not match the derived durable "
                "transport key; refusing (bound to a different receipt/AP identity)"
            )
        if self.sequence != sequence:
            raise GrantAuthorizationError(
                f"authorization sequence ({self.sequence}) does not match the request "
                f"sequence ({sequence}); refusing (bound to a different request)"
            )
        current = _time.time() if now is None else float(now)
        # ``NaN > x`` is False, so an unknown or non-finite clock must refuse rather than count as in-deadline.
        if not math.isfinite(current):
            raise GrantAuthorizationError(
                "current time is not a finite number (unknown clock); refusing to treat "
                "an authorization as in-deadline (never publish on an unknown clock)"
            )
        if current > self.not_valid_after:
            raise GrantAuthorizationError(
                "authorization has expired (not_valid_after is in the past); refusing "
                "to publish a native request on a stale authorization"
            )
        # A far-future deadline is refused too (see _MAX_WINDOW_SECONDS).
        if self.not_valid_after - current > self._MAX_WINDOW_SECONDS:
            raise GrantAuthorizationError(
                f"authorization lifetime exceeds the {self._MAX_WINDOW_SECONDS}s bound "
                "(not_valid_after is too far in the future); refusing an effectively "
                "unbounded authorization"
            )
        return self


def _require_nonce(value: object, label: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantAuthorizationError(f"{label} must be a string")
    if len(value) < _NONCE_MIN_LEN:
        raise GrantAuthorizationError(f"{label} must be non-empty")
    if len(value) > _NONCE_MAX_LEN:
        raise GrantAuthorizationError(f"{label} exceeds {_NONCE_MAX_LEN} chars")
    return value


# transport mode (the default never publishes a native request)


class GrantTransportMode:
    """What a :class:`NativeGrantTransportCoordinator` is permitted to do.

    ``PREPARE`` (the default) re-reads the Journal grant binding and runs the hello/claim handshake but refuses to
    publish a native request. ``ARMED_NATIVE`` may publish it, and only when the coordinator was built with a
    matching :class:`NativeGrantAuthorization`; the Lua runner's own gate still decides whether a call happens.
    There is deliberately no execute or grant mode.
    """

    PREPARE = "prepare"
    ARMED_NATIVE = "armed_native"

    _ALL = (PREPARE, ARMED_NATIVE)


# canonical key binding and identity digest (transport-specific)


def grant_transport_key_binding_payload(
    *, purpose: str, attempt_key: str, run_token: str, runner_id: str,
    runner_token: str, build_id: str, descriptor: GrantDescriptor = GRANT_DESCRIPTOR,
) -> str:
    """The domain-separated, length-framed key binding payload for the transport.

    Binds the transport ``purpose``, the whole fixed descriptor and the hello run identity (``attempt_key``,
    ``run_token`` envelope, ``runner_id``, ``runner_token``, ``build_id``). Every field is UTF-8 byte-length
    prefixed. The Lua runner re-derives the same payload and the request-identity digest embeds it.
    """
    return (
        _KEYBIND_SCHEME
        + framed_tag("purpose", purpose)
        + "|desc=" + descriptor.binding_segment()
        + framed_tag("att", attempt_key)
        + framed_tag("run", run_token)
        + framed_tag("rid", runner_id)
        + framed_tag("tok", runner_token)
        + framed_tag("bld", build_id)
    )


def derive_grant_transport_key(
    *, caller_label: str, binding: AttemptBinding,
    descriptor: GrantDescriptor = GRANT_DESCRIPTOR,
) -> str:
    """Derive the durable transport key, domain-separately, from what is handed off.

    A SHA-256 digest over the transport purpose, the whole descriptor, the run envelope's committed identity
    (run label, ``rid``, ``bld``), the operator attestation, ``seed`` / ``team`` / ``slot`` and build-hash fields and
    the caller's label as one framed field. The key is ``<scheme>-<hex digest>``, never the label itself. The
    per-instance ``runner_token`` is not part of it (it is minted after the bootstrap that must carry the key); it
    is bound at claim time and in the request id. Raises :class:`GrantTransportStateError` on a non-envelope
    ``run_token`` or a bad label.
    """
    import hashlib

    binding = binding.validate()
    if isinstance(caller_label, bool) or not isinstance(caller_label, str) or not caller_label:
        raise GrantTransportStateError("caller_label must be a non-empty string")
    if len(caller_label) > _FIELD_MAX_LEN:
        raise GrantTransportStateError(f"caller_label exceeds {_FIELD_MAX_LEN} chars")
    env = parse_run_envelope(binding.run_token)
    if env is None:
        raise GrantTransportStateError(
            "binding.run_token is not a canonical run-token envelope; cannot derive a "
            "durable transport key bound to the run identity"
        )
    payload = [
        _DERIVEKEY_SCHEME,
        framed_tag("purpose", GRANT_TRANSPORT_PURPOSE),
        "|desc=" + descriptor.binding_segment(),
        framed_tag("label", caller_label),
        "|env=",
        framed_tag("run", env["run"]),
        framed_tag("rid", env["rid"]),
        framed_tag("bld", env["bld"]),
        "|bind=",
    ]
    for fname in (
        "operator_attestation", "seed", "team", "slot",
        "exe_sha256", "loader_sha256", "code_pointer_hex",
    ):
        payload.append(framed_tag(fname, getattr(binding, fname)))
    digest = hashlib.sha256("".join(payload).encode("utf-8")).hexdigest()
    return f"{_DERIVEKEY_SCHEME}-{digest}"


def _expected_reqid(
    *, protocol_version: int, purpose: str, role: str, attempt_key: str,
    run_token: str, runner_id: str, runner_token: str, build_id: str, sequence: int,
    descriptor: GrantDescriptor = GRANT_DESCRIPTOR,
) -> str:
    """The canonical request-identity digest the Lua runner must echo.

    Covers the protocol version, purpose, role, the full key binding and the sequence, so a stale ack for another
    request yields a different digest.
    """
    return (
        _REQID_SCHEME
        + f"|pv={protocol_version}"
        + framed_tag("role", role)
        + "|kb=" + grant_transport_key_binding_payload(
            purpose=purpose, attempt_key=attempt_key, run_token=run_token,
            runner_id=runner_id, runner_token=runner_token, build_id=build_id,
            descriptor=descriptor,
        )
        + f"|seq={sequence}"
    )


def _expected_ack(
    attempt_key: str, sequence: int, purpose: str = GRANT_TRANSPORT_PURPOSE,
) -> str:
    """The exact ack string the Lua runner must return on acceptance.

    The one-shot purpose yields the original string; any other (session) purpose appends a length-framed
    ``|p#<len>:<purpose>`` suffix.
    """
    base = f"{_ACK_SCHEME}|k#{utf8_length(attempt_key)}:{attempt_key}|seq={sequence}"
    if purpose == GRANT_TRANSPORT_PURPOSE:
        return base
    return base + f"|p#{utf8_length(purpose)}:{purpose}"


# Native disposition strings; they mirror bridge.journal_transport._TRANSPORT_NATIVE_DISPOSITIONS.
NATIVE_DISPOSITION_NONE = "none"
NATIVE_DISPOSITION_AMBIGUOUS = "ambiguous"
NATIVE_DISPOSITION_DELIVERED_IN_MEMORY = "delivered_in_memory"


def native_disposition_for_response(
    response: "NativeGrantResponse", request: "NativeGrantRequest",
) -> "tuple[str, dict[str, Any]]":
    """Classify the native disposition of a validated, request-matched response.

    Returns ``(disposition, native_facts)``. ``none``: no native effect occurred or was possible (a preparation
    request, a refusal, or no call issued). ``ambiguous``: a call was or may have been issued but its effect is
    uncertain (it did not return, or the delta was missing, nonzero off-target or zero); this blocks globally and is
    never retried. ``delivered_in_memory``: the call returned and the measured delta equals the fixed target
    exactly. ``native_facts`` carries the raw call and quantity facts for persistence; unknown values stay ``None``.
    """
    facts: dict[str, Any] = {
        "native_requested": bool(request.native_requested),
        "call_issued": bool(response.call_issued),
        "call_returned": bool(response.call_returned),
        "observed_delta": bool(response.observed_delta),
        "before_qty": response.before_qty,
        "after_qty": response.after_qty,
        "measured_delta": response.measured_delta,
    }
    # A refusal, a preparation handshake or a call that was never issued has no native effect.
    if not response.accepted or not request.native_requested or not response.call_issued:
        return NATIVE_DISPOSITION_NONE, facts
    # After issuance the only clean success is a returned call with the exact target delta; every other outcome
    # (fault, lost readback, off-target, missing or zero delta) is ambiguous.
    if (
        (response.call_returned or getattr(response, "weapon_partial", False) is True)
        and response.observed_delta
        and response.measured_delta == request.descriptor.quantity
    ):
        return NATIVE_DISPOSITION_DELIVERED_IN_MEMORY, facts
    return NATIVE_DISPOSITION_AMBIGUOUS, facts


def prepare_recorded_receipt_grant(
    journal, *, receipt_idx: int, attempt_binding: AttemptBinding,
    operator_authorization_ref: str,
):
    """Bind an already-ingested receipt to one intent in its original Journal.

    The caller owns the current-session Journal and must initialize the grant extension first. Duplicate or
    ambiguous intents use the Journal's existing refusal rules.
    """
    from .journal import Journal, DeliveryError
    from .grant_binding import build_grant_binding
    from .receipt_snapshot import ReceiptSnapshot

    if not isinstance(journal, Journal):
        raise GrantTransportStateError("expected the current session's Journal")
    if type(receipt_idx) is not int or receipt_idx < 0:
        raise DeliveryError("receipt_idx must be a nonnegative integer")
    identity = journal.get_identity()
    if identity is None:
        raise DeliveryError("cannot prepare a grant without a bound identity")
    receipt = next((r for r in journal.iter_receipts() if r.index == receipt_idx), None)
    if receipt is None:
        raise DeliveryError(f"receipt {receipt_idx} is not recorded; no grant prepared")
    snapshot = ReceiptSnapshot(
        receipt_idx=receipt.index, item_id=receipt.item_id,
        location_id=receipt.location_id, sender_player=receipt.sender_player,
        flags=receipt.flags, schema_version=identity.schema_version,
        game=identity.game, seed=identity.seed, team=identity.team,
        slot=identity.slot, save_attestation=identity.save_attestation,
    )
    bound = build_grant_binding(
        snapshot, attempt_binding,
        operator_authorization_ref=operator_authorization_ref,
    )
    delivery_id = journal.record_delivery_intent(
        receipt.index, receipt.item_id, grant_binding=bound,
    )
    return journal.read_validated_grant_for_publication(delivery_id)


# value types


@dataclass(frozen=True)
class NativeGrantRequest:
    """The coordinator's single native-grant request, bound to one claimed attempt.

    ``native_requested`` is ``True`` for an armed request and ``False`` for a nonarming preparation handshake.
    ``native_performed`` is always ``False`` on the request: this side performs nothing native.
    """

    protocol_version: int
    purpose: str
    attempt_key: str
    run_token: str
    runner_id: str
    runner_token: str
    build_id: str
    sequence: int
    descriptor: GrantDescriptor
    grant_delivery_id: int
    native_requested: bool

    def to_record(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "purpose": self.purpose,
            "role": GRANT_REQUEST_ROLE,
            "attempt_key": self.attempt_key,
            "run_token": self.run_token,
            "runner_id": self.runner_id,
            "runner_token": self.runner_token,
            "build_id": self.build_id,
            "sequence": self.sequence,
            "descriptor": self.descriptor.to_record(),
            "grant_delivery_id": self.grant_delivery_id,
            # native_performed is fixed False: this side performs nothing native.
            "native_requested": self.native_requested,
            "native_performed": False,
        }

    def expected_reqid(self) -> str:
        return _expected_reqid(
            protocol_version=self.protocol_version,
            purpose=self.purpose,
            role=GRANT_REQUEST_ROLE,
            attempt_key=self.attempt_key,
            run_token=self.run_token,
            runner_id=self.runner_id,
            runner_token=self.runner_token,
            build_id=self.build_id,
            sequence=self.sequence,
            descriptor=self.descriptor,
        )

    def expected_ack(self) -> str:
        return _expected_ack(self.attempt_key, self.sequence, self.purpose)


@dataclass(frozen=True)
class NativeGrantResponse:
    """A validated native-grant response record returned by the Lua runner.

    Besides the runner's decision (``accepted``, ``ack``, refusal ``reason``, request-identity digest) it carries
    separate facts: ``request_accepted``; ``call_issued`` (a native call was issued); ``call_returned`` (it returned
    without a Lua error); ``observed_delta`` (the item quantity rose by exactly the fixed target);
    ``saved_persistence`` (always ``False``: no persistence claim). ``native_performed`` mirrors ``call_issued``.
    """

    accepted: bool
    ack: Optional[str]
    reason: Optional[str]
    request_id: Optional[str]
    protocol_version: int
    purpose: str
    attempt_key: str
    run_token: str
    runner_id: str
    runner_token: str
    build_id: str
    sequence: int
    descriptor: GrantDescriptor
    grant_delivery_id: int
    request_accepted: bool
    call_issued: bool
    call_returned: bool
    observed_delta: bool
    saved_persistence: bool
    native_performed: bool
    # Quantity before and after the call and the measured delta; ``None`` when unknown, never fabricated as 0.
    # ``observed_delta`` is true iff ``measured_delta`` equals the fixed target.
    before_qty: Optional[int] = None
    after_qty: Optional[int] = None
    measured_delta: Optional[int] = None
    # Session weapon_acquire only: result "acquired_partial", the call faulted after the game added the weapon.
    # ``call_returned`` stays False; this flag alone relaxes the delta/return invariant.
    weapon_partial: bool = False
    # The decoded blob, for diagnostics; excluded from equality. ``revalidated()`` uses the declared fields.
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def _to_canonical_record(self) -> dict[str, Any]:
        """Reflect the declared fields back into a decoded-response record for re-validation."""
        rec: dict[str, Any] = {
            "protocol_version": self.protocol_version,
            "purpose": self.purpose,
            "role": GRANT_RESPONSE_ROLE,
            "accepted": self.accepted,
            "attempt_key": self.attempt_key,
            "run_token": self.run_token,
            "runner_id": self.runner_id,
            "runner_token": self.runner_token,
            "build_id": self.build_id,
            "sequence": self.sequence,
            "grant_delivery_id": self.grant_delivery_id,
            "request_accepted": self.request_accepted,
            "call_issued": self.call_issued,
            "call_returned": self.call_returned,
            "observed_delta": self.observed_delta,
            "saved_persistence": self.saved_persistence,
            "native_performed": self.native_performed,
            "descriptor": (
                self.descriptor.to_record()
                if isinstance(self.descriptor, GrantDescriptor)
                else self.descriptor
            ),
        }
        if self.before_qty is not None:
            rec["before_qty"] = self.before_qty
        if self.after_qty is not None:
            rec["after_qty"] = self.after_qty
        if self.measured_delta is not None:
            rec["measured_delta"] = self.measured_delta
        if self.weapon_partial:
            rec["weapon_result"] = "acquired_partial"
        if self.ack is not None:
            rec["ack"] = self.ack
        if self.reason is not None:
            rec["reason"] = self.reason
        if self.request_id is not None:
            rec["request_id"] = self.request_id
        return rec

    def revalidated(self) -> "NativeGrantResponse":
        """Return a strictly re-validated copy, built from the declared fields rather than ``raw``.

        Catches a response made by direct construction or ``dataclasses.replace`` with a truthy non-bool.
        """
        purpose = self.purpose if self.purpose in _KNOWN_TRANSPORT_PURPOSES else GRANT_TRANSPORT_PURPOSE
        return type(self).validate(self._to_canonical_record(), purpose=purpose)

    @classmethod
    def validate(
        cls, data: Any, *, purpose: str = GRANT_TRANSPORT_PURPOSE,
    ) -> "NativeGrantResponse":
        """Strictly validate a decoded response blob. Raises :class:`GrantTransportSchemaError`.

        Requires the response role, protocol version and purpose, the identity strings, the fixed descriptor and
        strict booleans for each fact, with ``native_performed == call_issued`` and ``saved_persistence`` False.
        ``ack`` is required on acceptance and dropped on refusal.
        """
        if not isinstance(data, dict):
            raise GrantTransportSchemaError("response root must be a JSON object")
        where = "response"
        pv = data.get("protocol_version")
        if not is_strict_int(pv):
            raise GrantTransportSchemaError(f"{where}: protocol_version must be an int")
        if pv != GRANT_TRANSPORT_PROTOCOL_VERSION:
            raise GrantTransportSchemaError(
                f"{where}: protocol_version must be {GRANT_TRANSPORT_PROTOCOL_VERSION}, "
                f"got {pv!r}"
            )
        expected_purpose = purpose
        purpose = data.get("purpose")
        if expected_purpose not in _KNOWN_TRANSPORT_PURPOSES or purpose != expected_purpose:
            raise GrantTransportSchemaError(
                f"{where}: purpose must be {expected_purpose!r}, got {purpose!r}"
            )
        role = data.get("role")
        if role != GRANT_RESPONSE_ROLE:
            raise GrantTransportSchemaError(
                f"{where}: role must be {GRANT_RESPONSE_ROLE!r}, got {role!r}"
            )
        accepted = data.get("accepted")
        if not isinstance(accepted, bool):
            raise GrantTransportSchemaError(f"{where}: accepted must be a bool")
        request_accepted = _require_strict_bool(data, "request_accepted", where)
        call_issued = _require_strict_bool(data, "call_issued", where)
        call_returned = _require_strict_bool(data, "call_returned", where)
        observed_delta = _require_strict_bool(data, "observed_delta", where)
        # saved_persistence is fixed False: this transport never claims persistence.
        saved_persistence = _require_strict_false(data, "saved_persistence", where)
        # The call's issuance is the only native effect accounted for.
        native_performed = _require_strict_bool(data, "native_performed", where)
        if native_performed is not call_issued:
            raise GrantTransportSchemaError(
                f"{where}: native_performed ({native_performed!r}) must equal "
                f"call_issued ({call_issued!r}); the only accounted native effect is "
                "the single call's issuance"
            )
        if call_returned and not call_issued:
            raise GrantTransportSchemaError(
                f"{where}: call_returned is true but call_issued is false (a call "
                "cannot return without being issued)"
            )
        raw_desc = data.get("descriptor")
        weapon_partial = bool(
            purpose == SESSION_GRANT_PURPOSE and data.get("weapon_result") == "acquired_partial"
            and isinstance(raw_desc, dict) and raw_desc.get("method_name") == "acquireWeaponItem"
            and call_issued and observed_delta and not call_returned
        )
        if observed_delta and not call_returned and not weapon_partial:
            raise GrantTransportSchemaError(
                f"{where}: observed_delta is true but call_returned is false (a delta "
                "cannot be observed without the call returning)"
            )
        # Measured numeric facts are optional; absent means unknown (None).
        before_qty = _optional_int_fact(data, "before_qty", where)
        after_qty = _optional_int_fact(data, "after_qty", where)
        measured_delta = _optional_int_fact(data, "measured_delta", where)
        # With both endpoints known, the delta must equal after - before.
        if (
            before_qty is not None and after_qty is not None
            and measured_delta is not None and measured_delta != after_qty - before_qty
        ):
            raise GrantTransportSchemaError(
                f"{where}: measured_delta ({measured_delta}) does not equal "
                f"after_qty - before_qty ({after_qty - before_qty}); refusing an "
                "inconsistent numeric report"
            )
        # observed_delta is true iff a known measured_delta equals the descriptor quantity; anything else is an
        # inconsistent report.
        try:
            descriptor = GrantDescriptor.validate_record(
                data.get("descriptor"), where + ".descriptor"
            )
        except GrantSchemaError as exc:
            raise GrantTransportSchemaError(str(exc)) from exc
        target = descriptor.quantity
        if observed_delta:
            if measured_delta is None:
                raise GrantTransportSchemaError(
                    f"{where}: observed_delta is true but measured_delta is unknown; "
                    "the exact-target claim requires a measured delta"
                )
            if measured_delta != target:
                raise GrantTransportSchemaError(
                    f"{where}: observed_delta is true but measured_delta "
                    f"({measured_delta}) is not the fixed target ({target}); refusing"
                )
        elif measured_delta is not None and measured_delta == target:
            raise GrantTransportSchemaError(
                f"{where}: measured_delta equals the fixed target ({target}) but "
                "observed_delta is false; refusing an inconsistent report"
            )
        attempt_key = _require_bounded_transport_string(data, "attempt_key", where)
        run_token = _require_bounded_transport_string(data, "run_token", where)
        runner_id = _require_bounded_transport_string(data, "runner_id", where)
        runner_token = _require_bounded_transport_string(data, "runner_token", where)
        build_id = _require_bounded_transport_string(data, "build_id", where)
        sequence = _require_transport_sequence(data, "sequence", where)
        grant_delivery_id = data.get("grant_delivery_id")
        if not is_strict_int(grant_delivery_id) or grant_delivery_id < 0:
            raise GrantTransportSchemaError(
                f"{where}: grant_delivery_id must be a non-negative int"
            )
        request_id = data.get("request_id")
        if request_id is not None and (
            isinstance(request_id, bool)
            or not isinstance(request_id, str)
            or not request_id
            or len(request_id) > _REQID_MAX_LEN
        ):
            raise GrantTransportSchemaError(
                f"{where}: request_id must be a non-empty bounded string or null"
            )
        ack = data.get("ack")
        if accepted:
            if isinstance(ack, bool) or not isinstance(ack, str) or not ack:
                raise GrantTransportSchemaError(
                    f"{where}: an accepted response must carry a non-empty ack string"
                )
            if len(ack) > _REQID_MAX_LEN:
                raise GrantTransportSchemaError(
                    f"{where}: ack exceeds {_REQID_MAX_LEN} chars"
                )
        else:
            ack = None
        reason = data.get("reason")
        if reason is not None and (
            isinstance(reason, bool) or not isinstance(reason, str)
            or len(reason) > _FIELD_MAX_LEN
        ):
            raise GrantTransportSchemaError(
                f"{where}: reason must be a bounded string or null"
            )
        if request_accepted is not accepted:
            raise GrantTransportSchemaError(
                f"{where}: request_accepted ({request_accepted!r}) must equal accepted "
                f"({accepted!r})"
            )
        return cls(
            accepted=accepted,
            ack=ack,
            reason=reason,
            request_id=request_id,
            protocol_version=pv,
            purpose=purpose,
            attempt_key=attempt_key,
            run_token=run_token,
            runner_id=runner_id,
            runner_token=runner_token,
            build_id=build_id,
            sequence=sequence,
            descriptor=descriptor,
            grant_delivery_id=grant_delivery_id,
            request_accepted=request_accepted,
            call_issued=call_issued,
            call_returned=call_returned,
            observed_delta=observed_delta,
            saved_persistence=saved_persistence,
            native_performed=native_performed,
            before_qty=before_qty,
            after_qty=after_qty,
            measured_delta=measured_delta,
            weapon_partial=weapon_partial,
            raw=data,
        )


def _require_strict_bool(data: Any, key: str, where: str) -> bool:
    """The key must be present and a strict boolean (never a truthy alias)."""
    if key not in data:
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be present (a missing flag is refused)"
        )
    value = data[key]
    if not isinstance(value, bool):
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be a strict boolean, got {value!r}"
        )
    return value


def _optional_int_fact(data: Any, key: str, where: str) -> Optional[int]:
    """An optional measured integer fact: a strict int when present, else ``None``.

    ``bool`` and ``float`` (even integer-valued) are refused; an absent key stays unknown, not 0.
    """
    if key not in data:
        return None
    value = data[key]
    if value is None:
        return None
    if not is_strict_int(value):
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be a strict integer when present, got {value!r}"
        )
    return value


# Transport-typed strict readers: they raise GrantTransportSchemaError so every transport validation failure is
# one error family.


def _require_strict_false(data: Any, key: str, where: str) -> bool:
    """The key must be present and the strict boolean ``False`` (never defaulted)."""
    if key not in data:
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be present and false (a missing false-flag is refused)"
        )
    value = data[key]
    if value is not False:
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be the strict boolean false, got {value!r}"
        )
    return False


def _require_bounded_transport_string(data: Any, key: str, where: str) -> str:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantTransportSchemaError(f"{where}: {key!r} must be a string")
    if len(value) < _FIELD_MIN_LEN:
        raise GrantTransportSchemaError(f"{where}: {key!r} must be non-empty")
    if len(value) > _FIELD_MAX_LEN:
        raise GrantTransportSchemaError(f"{where}: {key!r} exceeds {_FIELD_MAX_LEN} chars")
    return value


def _require_transport_sequence(data: Any, key: str, where: str) -> int:
    value = data.get(key)
    if not is_strict_int(value):
        raise GrantTransportSchemaError(f"{where}: {key!r} must be an int")
    if value < SEQUENCE_MIN or value > SEQUENCE_MAX:
        raise GrantTransportSchemaError(
            f"{where}: {key!r} must be in [{SEQUENCE_MIN}, {SEQUENCE_MAX}]"
        )
    return value


# the coordinator


class NativeGrantTransportCoordinator:
    """Drives the ordered one-shot direct-ID grant handoff for one attempt, bound to one validated Journal grant.

    Lifecycle; each step refuses if called out of order: :meth:`read_hello`, :meth:`baseline_existing_hello`,
    :meth:`accept_fresh_hello` (the token must differ from the baseline), :meth:`claim` (durable claim through the
    store; the binding's ``run_token`` must be a canonical envelope naming the announced runner),
    :meth:`publish_request` (re-reads the Journal grant at the call boundary and publishes by no-clobber exclusive
    create; a native request needs the arming authorization) and :meth:`record_response_outcome` (strictly
    compares the response to the request and records one immutable outcome).

    Single use: after a publish, or an ambiguous publish, it never publishes again.
    """

    def __init__(
        self,
        directory: str,
        store: GrantAttemptStore,
        journal: "Any",
        caller_label: str,
        binding: AttemptBinding,
        *,
        session_nonce: str,
        mode: str = GrantTransportMode.PREPARE,
        authorization: Optional[NativeGrantAuthorization] = None,
        descriptor: GrantDescriptor = GRANT_DESCRIPTOR,
        purpose: str = GRANT_TRANSPORT_PURPOSE,
        hello_filename: str = HELLO_FILENAME,
        request_filename: str = REQUEST_FILENAME,
        response_filename: str = RESPONSE_FILENAME,
    ) -> None:
        from .journal import Journal  # Lazy import to avoid an import cycle at module load.

        if purpose not in _KNOWN_TRANSPORT_PURPOSES:
            raise GrantTransportStateError(f"unsupported transport purpose {purpose!r}")
        for fname in (hello_filename, request_filename, response_filename):
            if not isinstance(fname, str) or not fname or os.path.basename(fname) != fname:
                raise GrantTransportStateError("transport filenames must be bare file names")
        self._purpose = purpose
        self._hello_filename = hello_filename
        self._request_filename = request_filename
        self._response_filename = response_filename

        if not isinstance(directory, str) or not directory:
            raise GrantTransportStateError(
                "transport directory must be a non-empty path string"
            )
        if isinstance(caller_label, bool) or not isinstance(caller_label, str) or not caller_label:
            raise GrantTransportStateError("caller_label must be a non-empty string")
        if not isinstance(journal, Journal):
            raise GrantTransportStateError(
                "journal must be a bridge.journal.Journal (the SAME grant-binding "
                "transaction owner; this coordinator opens no second database)"
            )
        if mode not in GrantTransportMode._ALL:
            raise GrantTransportStateError(
                f"unsupported mode {mode!r}; one of {GrantTransportMode._ALL}"
            )
        _require_nonce(session_nonce, "session_nonce")
        self._dir = directory
        self._store = store
        self._journal = journal
        self._binding = binding.validate()
        self._caller_label = caller_label
        self._session_nonce = session_nonce
        self._mode = mode
        # Validate the authorization for this session now, so an ARMED_NATIVE coordinator cannot be built with a
        # stale, foreign or dry one. In PREPARE mode it arms nothing.
        if authorization is not None:
            if not isinstance(authorization, NativeGrantAuthorization):
                raise GrantAuthorizationError(
                    "authorization must be a NativeGrantAuthorization"
                )
            authorization.validate_for_session(self._session_nonce, purpose=self._purpose)
        if mode == GrantTransportMode.ARMED_NATIVE and authorization is None:
            raise GrantAuthorizationError(
                "ARMED_NATIVE mode requires a NativeGrantAuthorization bound to this "
                "session; refusing to arm without an explicit separate authorization"
            )
        self._authorization = authorization
        self._descriptor = GrantDescriptor.validate_record(
            descriptor.to_record(), "coordinator descriptor"
        )
        # The caller supplies only a label; the key that is claimed, published and echoed is derived from the
        # purpose, descriptor, binding (including the run envelope) and label.
        self._attempt_key = derive_grant_transport_key(
            caller_label=caller_label, binding=self._binding, descriptor=self._descriptor,
        )
        self._baseline_token: Optional[str] = None
        self._baselined = False
        self._fresh_hello: Optional[RunnerHello] = None
        self._claimed = False
        self._chosen: Optional[bool] = None
        self._request: Optional[NativeGrantRequest] = None
        self._published = False
        self._publish_ambiguous = False
        self._outcome_recorded = False

    # properties

    @property
    def directory(self) -> str:
        return self._dir

    @property
    def hello_path(self) -> str:
        return os.path.join(self._dir, self._hello_filename)

    @property
    def request_path(self) -> str:
        return os.path.join(self._dir, self._request_filename)

    @property
    def response_path(self) -> str:
        return os.path.join(self._dir, self._response_filename)

    @property
    def attempt_key(self) -> str:
        """The derived durable transport key (distinct from :attr:`caller_label`)."""
        return self._attempt_key

    @property
    def caller_label(self) -> str:
        return self._caller_label

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_armed(self) -> bool:
        """True iff this coordinator may publish a native request (ARMED_NATIVE with an authorization)."""
        return (
            self._mode == GrantTransportMode.ARMED_NATIVE
            and self._authorization is not None
        )

    @property
    def authorizes_native_publication(self) -> bool:
        """Always ``False``: arming unlocks publication of the request, not native authority."""
        return False

    @property
    def descriptor(self) -> GrantDescriptor:
        return self._descriptor

    @property
    def published_request(self) -> Optional[NativeGrantRequest]:
        return self._request

    @property
    def publish_ambiguous(self) -> bool:
        return self._publish_ambiguous

    # step 1: read the runner hello

    def read_hello(self) -> Optional[RunnerHello]:
        data = read_capped_json(self.hello_path)
        if data is None:
            return None
        return RunnerHello.validate(data)

    # step 2: baseline any pre-existing hello

    def baseline_existing_hello(self, existing: Optional[RunnerHello]) -> None:
        if self._baselined:
            raise GrantTransportStateError("baseline already taken; it is one-shot")
        if existing is not None and not isinstance(existing, RunnerHello):
            raise GrantTransportStateError(
                "baseline requires a validated RunnerHello or None"
            )
        self._baseline_token = None if existing is None else existing.runner_token
        self._baselined = True

    # step 3: accept the fresh hello

    def accept_fresh_hello(self, fresh: RunnerHello) -> None:
        if not self._baselined:
            raise GrantTransportStateError(
                "cannot accept a fresh hello before baselining the existing one"
            )
        if self._fresh_hello is not None:
            raise GrantTransportStateError("a fresh hello was already accepted")
        if not isinstance(fresh, RunnerHello):
            raise GrantTransportStateError(
                "accept_fresh_hello requires a validated RunnerHello"
            )
        if self._baseline_token is not None and fresh.runner_token == self._baseline_token:
            raise GrantTransportStateError(
                "fresh hello token equals the baseline token; refusing a replayed "
                "old-runner hello (a fresh runner must mint a new unique token)"
            )
        self._fresh_hello = fresh

    # step 4: durable claim via the injected store

    def claim(self, *, chosen: bool = True) -> None:
        if self._fresh_hello is None:
            raise GrantTransportStateError("cannot claim before a fresh hello is accepted")
        if self._claimed:
            raise GrantTransportStateError("attempt already claimed; a claim is one-shot")
        if not run_token_binds_runner(
            self._binding.run_token,
            self._fresh_hello.runner_id,
            self._fresh_hello.runner_token,
            self._fresh_hello.build_id,
        ):
            raise GrantTransportStateError(
                "binding.run_token is not a canonical run-token envelope naming the "
                "announced runner (complete-parse, exact rid/tok/bld match); refusing "
                "to claim an attempt not bound to this runner instance"
            )
        try:
            result = self._store.claim(
                self._attempt_key, self._binding, chosen=chosen,
                require_no_unresolved=True,
            )
        except (ClaimConflict, OutcomeError) as exc:
            raise GrantTransportStateError(
                f"store refused the claim: {type(exc).__name__}: {exc}"
            ) from exc
        if not (result.claimed and result.authorizing is False and result.non_authorizing is True):
            raise GrantTransportStateError(
                "store returned a non-authorizing-invariant-violating claim"
            )
        self._chosen = chosen
        self._verify_committed_row(require_chosen=chosen, phase="post-claim")
        self._claimed = True

    def _verify_committed_row(self, *, require_chosen: bool, phase: str) -> None:
        rec = self._store.get_attempt(self._attempt_key)
        if rec is None:
            raise GrantTransportStateError(
                f"{phase}: reread found no store row for the committed key; refusing "
                "to proceed (the durable claim is not in the expected state)"
            )
        if rec.binding.differs_from(self._binding):
            raise GrantTransportStateError(
                f"{phase}: reread row binding differs from the claimed binding; refusing"
            )
        if rec.chosen is not require_chosen:
            raise GrantTransportStateError(
                f"{phase}: reread row chosen={rec.chosen!r} != expected "
                f"{require_chosen!r}; refusing"
            )
        if not rec.is_unfinished:
            raise GrantTransportStateError(
                f"{phase}: reread row is already resolved (outcome="
                f"{None if rec.outcome is None else rec.outcome.value!r}); refusing to "
                "publish/record over a resolved attempt"
            )

    # step 5: publish the single request via exclusive create

    def publish_request(self, sequence: int, *, grant_delivery_id: int, native: bool) -> NativeGrantRequest:
        """Publish the single transport request (descriptor, identity, delivery_id), no-clobber.

        ``grant_delivery_id`` names the Journal grant row; it is re-read here, so a legacy, terminal, corrupt or
        drifted binding refuses before any file is written. ``native`` selects a native request or a nonarming
        preparation handshake; a native request needs ARMED_NATIVE with a valid authorization. A pre-existing
        request file, or a write that raises, spends the attempt.
        """
        if not self._claimed:
            raise GrantTransportStateError(
                "cannot publish before the attempt is durably claimed"
            )
        if self._published:
            raise GrantTransportStateError(
                "the transport request was already published; it is not reissued"
            )
        if self._publish_ambiguous:
            raise GrantTransportStateError(
                "a prior publish left the attempt in an ambiguous/spent state; the "
                "request cannot be reissued"
            )
        if not isinstance(native, bool):
            raise GrantTransportStateError("native must be a strict bool")
        if not is_strict_int(sequence) or sequence < SEQUENCE_MIN or sequence > SEQUENCE_MAX:
            raise GrantTransportStateError(
                f"sequence must be an int in [{SEQUENCE_MIN}, {SEQUENCE_MAX}]"
            )
        if not is_strict_int(grant_delivery_id) or grant_delivery_id < 0:
            raise GrantTransportStateError(
                "grant_delivery_id must be a non-negative int"
            )
        # Arming gate: only an ARMED_NATIVE coordinator with an authorization publishes a native request.
        if native:
            if self._mode != GrantTransportMode.ARMED_NATIVE or self._authorization is None:
                raise GrantAuthorizationError(
                    "refusing to publish a NATIVE grant request: this coordinator is "
                    "not armed (default is nonarming PREPARE). Construct it with "
                    "mode=ARMED_NATIVE and a NativeGrantAuthorization bound to this "
                    "session to publish a native request."
                )
            # Bind the authorization to exactly this grant, run, key and sequence at the call boundary; a stale or
            # mismatched one is refused here, not only at construction.
            self._authorization.validate_for_request(
                session_nonce=self._session_nonce,
                grant_delivery_id=grant_delivery_id,
                run_token=self._binding.run_token,
                attempt_key=self._attempt_key,
                sequence=sequence,
                purpose=self._purpose,
            )

        assert self._fresh_hello is not None  # Guaranteed by _claimed.
        assert self._chosen is not None

        # Re-read the Journal grant at the call boundary: a legacy, terminal, corrupt or drifted binding raises
        # here and nothing is published.
        validated = self._read_and_check_grant(grant_delivery_id)

        # Re-read the committed transport row just before publishing; if it changed since the claim, fail closed.
        self._verify_committed_row(require_chosen=self._chosen, phase="pre-publish")

        request = NativeGrantRequest(
            protocol_version=GRANT_TRANSPORT_PROTOCOL_VERSION,
            purpose=self._purpose,
            attempt_key=self._attempt_key,
            run_token=self._binding.run_token,
            runner_id=self._fresh_hello.runner_id,
            runner_token=self._fresh_hello.runner_token,
            build_id=self._fresh_hello.build_id,
            sequence=sequence,
            descriptor=self._descriptor,
            grant_delivery_id=validated.delivery_id,
            native_requested=bool(native),
        )
        try:
            exclusive_write_json(self._dir, self._request_filename, request.to_record())
        except PublishCollision as exc:
            self._publish_ambiguous = True
            raise GrantTransportStateError(
                "a transport request file already exists (exclusive-create lost); the "
                "attempt is spent and the request is not reissued (a pre-existing file "
                "or a race winner leaves a spent attempt, not an automatic replay)"
            ) from exc
        except Exception as exc:
            self._publish_ambiguous = True
            raise GrantTransportPublishError(
                f"transport request publish failed or is ambiguous: "
                f"{type(exc).__name__}: {exc}; the attempt is spent and the request is "
                "not reissued (any possibly-written request is spent)"
            ) from exc
        self._published = True
        self._request = request
        return request

    def _read_and_check_grant(self, grant_delivery_id: int) -> "Any":
        """Re-read the Journal grant binding for ``grant_delivery_id`` and confirm it is this coordinator's attempt.

        Beyond :meth:`Journal.read_validated_grant_for_publication`, it requires a non-empty ``operator_assertion``,
        the same descriptor, the same run envelope (``run``/``rid``/``bld``) and the same operator, seed, team,
        slot and build fields as this coordinator's binding, and that re-deriving the transport key from the grant
        binding reproduces ``self._attempt_key``. A grant for another attempt is never published under this
        attempt's identity. Raises :class:`GrantTransportStateError`; returns the ``ValidatedGrant``.
        """
        from .journal import DeliveryError, GrantBindingStateError

        try:
            validated = self._journal.read_validated_grant_for_publication(grant_delivery_id)
        except (GrantBindingStateError, DeliveryError) as exc:
            raise GrantTransportStateError(
                f"refusing to publish: the Journal grant binding for delivery "
                f"{grant_delivery_id} did not validate at the call boundary ({exc}); "
                "no request is published (fail closed, never from an old read)"
            ) from exc
        # The Journal fixes both flags to False; check them rather than trust that.
        if validated.is_native_authority or validated.authorizes_native_publication:
            raise GrantTransportStateError(
                "the Journal grant binding unexpectedly claims native authority; "
                "refusing (preparation evidence is never native authority)"
            )
        if not (isinstance(validated.operator_assertion, str) and validated.operator_assertion):
            raise GrantTransportStateError(
                "the Journal grant binding carries no operator_assertion; refusing to "
                "publish a transport request for a grant missing its disposable-save "
                "assertion"
            )
        # The grant-bound AttemptBinding must be the attempt this coordinator claimed. run_token is compared by its
        # stable parts (run/rid/bld) only: the per-instance ``tok`` is minted after the grant is bound and is not in
        # the key. Every other field must be byte-equal.
        grant_binding = getattr(validated, "binding", None)
        if getattr(grant_binding, "descriptor", None) != self._descriptor:
            raise GrantTransportStateError("committed receipt descriptor differs from coordinator")
        grant_attempt_binding = getattr(grant_binding, "attempt_binding", None)
        if grant_attempt_binding is None:
            raise GrantTransportStateError(
                "the validated Journal grant exposes no attempt_binding to compare "
                "against the coordinator's committed binding; refusing (fail closed)"
            )
        for field_name in (
            "operator_attestation", "seed", "team", "slot",
            "exe_sha256", "loader_sha256", "code_pointer_hex",
        ):
            if getattr(grant_attempt_binding, field_name) != getattr(self._binding, field_name):
                raise GrantTransportStateError(
                    "the Journal grant binding's AttemptBinding does not match this "
                    f"coordinator's committed binding ({field_name} differs); refusing "
                    "to publish a grant bound to a DIFFERENT attempt under this "
                    "attempt's identity (it is not enough that each row is individually "
                    "valid)"
                )
        grant_env = parse_run_envelope(grant_attempt_binding.run_token)
        self_env = parse_run_envelope(self._binding.run_token)
        if grant_env is None or self_env is None:
            raise GrantTransportStateError(
                "a run_token is not a canonical envelope; refusing to compare bindings "
                "(fail closed)"
            )
        for part in ("run", "rid", "bld"):
            if grant_env[part] != self_env[part]:
                raise GrantTransportStateError(
                    "the Journal grant binding's run envelope does not match this "
                    f"coordinator's run ({part} differs); refusing (bound to a "
                    "different run/attempt)"
                )
        for field_name in ("seed", "team", "slot"):
            if getattr(grant_attempt_binding, field_name) != getattr(self._binding, field_name):
                raise GrantTransportStateError(
                    f"the Journal grant binding's AP identity ({field_name}) does not "
                    "match this coordinator's claimed AP identity; refusing"
                )
        # Re-deriving the key from the grant-bound binding must reproduce the key we claimed and published under.
        regrant_key = derive_grant_transport_key(
            caller_label=self._caller_label, binding=grant_attempt_binding,
            descriptor=validated.binding.descriptor,
        )
        if regrant_key != self._attempt_key:
            raise GrantTransportStateError(
                "the durable transport key re-derived from the Journal grant binding "
                "does not equal this coordinator's attempt_key; the grant is bound to a "
                "different attempt identity (refusing to publish)"
            )
        return validated

    # step 6: record the immutable transport outcome

    def record_response_outcome(self, response: NativeGrantResponse) -> AttemptOutcome:
        """Compare ``response`` exactly to the published request, then record one outcome.

        Must follow a successful :meth:`publish_request`. The response is strictly re-validated and matched on the
        request-identity digest, every identity field, the descriptor, the delivery_id and (on accept) the ack.
        It records :attr:`AttemptOutcome.COMPLETED` (round-tripped and matched) or ``FAILED`` (the runner refused
        this request); the outcome is write-once. A binding failure records nothing, so the attempt stays unresolved
        and non-retryable. ``COMPLETED`` is a transport fact only; the response's separate facts say what the
        runner reported.
        """
        if not self._published or self._request is None:
            raise GrantTransportStateError(
                "cannot record an outcome before a request is published"
            )
        if self._outcome_recorded:
            raise GrantTransportStateError(
                "an outcome was already recorded; it is write-once"
            )
        if not isinstance(response, NativeGrantResponse):
            raise GrantTransportStateError(
                "record_response_outcome requires a validated NativeGrantResponse"
            )
        # isinstance proves only the type; a public dataclass can be built directly or mutated past the schema.
        try:
            response = response.revalidated()
        except GrantTransportSchemaError as exc:
            raise GrantTransportStateError(
                "transport response fails strict revalidation at the consumption "
                f"boundary ({exc}); refusing to record (the object was not produced by, "
                "or was mutated after, strict validation). No outcome recorded; the "
                "attempt remains unresolved."
            ) from exc
        if response.saved_persistence is not False:
            raise GrantTransportStateError(
                "a transport response can never claim saved persistence"
            )

        req = self._request

        if response.request_id is None:
            raise GrantTransportStateError(
                "transport response carries no request-identity digest; it cannot be "
                "bound to the published request (refusing to record an unverifiable "
                "response)"
            )
        if response.request_id != req.expected_reqid():
            raise GrantTransportStateError(
                "transport response request-identity digest does not match the "
                "published request; refusing a stale/tampered response for a different "
                "request (no outcome recorded; the attempt remains unresolved)"
            )

        mismatches = []
        for name, got, want in (
            ("protocol_version", response.protocol_version, req.protocol_version),
            ("purpose", response.purpose, req.purpose),
            ("attempt_key", response.attempt_key, req.attempt_key),
            ("run_token", response.run_token, req.run_token),
            ("runner_id", response.runner_id, req.runner_id),
            ("runner_token", response.runner_token, req.runner_token),
            ("build_id", response.build_id, req.build_id),
            ("sequence", response.sequence, req.sequence),
            ("grant_delivery_id", response.grant_delivery_id, req.grant_delivery_id),
            ("descriptor", response.descriptor, req.descriptor),
        ):
            if got != want:
                mismatches.append(name)
        if mismatches:
            raise GrantTransportStateError(
                "transport response does not exact-match the published request "
                f"(fields differ: {', '.join(mismatches)}); refusing to record "
                "(no outcome; the attempt remains unresolved)"
            )

        bound = f"attempt={req.attempt_key} seq={req.sequence} delivery={req.grant_delivery_id}"
        # Transport completion (did the handshake round-trip and match?) drives the AttemptOutcome; the native
        # disposition (what the call did) drives the delivery state (see Journal.record_transport_response).
        disposition, native_facts = native_disposition_for_response(response, req)
        if response.accepted is True:
            if response.ack != req.expected_ack():
                raise GrantTransportStateError(
                    "accepted transport response ack string does not match the "
                    "canonical ack for the published request; refusing to complete on "
                    "a wrong ack (no outcome recorded; the attempt remains unresolved)"
                )
            outcome = AttemptOutcome.COMPLETED
            detail = (
                "direct-ID grant TRANSPORT handoff round-tripped and matched against "
                f"the Lua runner ({bound}; purpose={GRANT_TRANSPORT_PURPOSE}; "
                f"native_requested={req.native_requested}; "
                f"call_issued={response.call_issued} call_returned={response.call_returned} "
                f"observed_delta={response.observed_delta} "
                f"before={native_facts.get('before_qty')} "
                f"after={native_facts.get('after_qty')} "
                f"measured_delta={native_facts.get('measured_delta')}); "
                f"native_disposition={disposition}; TRANSPORT ONLY -- a void return / "
                "nonzero-nontarget / zero delta is NOT persistence and NOT a grant; "
                "saved_persistence is never claimed here; options_proposal=nil remains "
                "UNTESTED"
            )
        else:
            outcome = AttemptOutcome.FAILED
            reason = response.reason or "no reason given"
            detail = (
                "direct-ID grant TRANSPORT handoff REFUSED by the Lua runner "
                f"({bound}; reason: {reason}); native_disposition={disposition}; "
                "TRANSPORT ONLY -- NOT a native/grant/save success and NOT an AP receipt"
            )
        # Use the structured seam when the store has it (JournalTransportStore maps the disposition to the delivery
        # state and persists the numeric facts); a plain AttemptLedger only owns the transport attempt.
        record_structured = getattr(self._store, "record_transport_outcome", None)
        if callable(record_structured):
            record_structured(
                self._attempt_key, outcome,
                transport_completed=(outcome is AttemptOutcome.COMPLETED),
                native_disposition=disposition, native_facts=native_facts,
                detail=detail,
            )
        else:
            self._store.record_outcome(self._attempt_key, outcome, detail=detail)
        self._outcome_recorded = True
        return outcome

    # convenience: the canonical run-token envelope builder (shared)

    @staticmethod
    def build_run_token(run_label: str, runner_id: str, runner_token: str, build_id: str) -> str:
        return build_run_envelope(run_label, runner_id, runner_token, build_id)

    @staticmethod
    def parse_run_token(run_token: str) -> Optional[dict[str, str]]:
        return parse_run_envelope(run_token)


# The Journal-backed transport store (no second DB).


class JournalTransportStore:
    """A :class:`~bridge.grant_descriptors.GrantAttemptStore` backed by the Journal's grant-bound ``deliveries`` row.

    The one-shot claim is the Journal ``INTENT`` row from ``record_delivery_intent``. ``claim`` confirms that row
    is still grant-bound, in ``INTENT`` and without a transport status, then stamps the transport publication
    marker. ``get_attempt`` rereads the row as an :class:`AttemptRecord`. ``record_outcome`` records the terminal
    transport response, moving the row to ``DELIVERED`` / ``FAILED`` write-once. One instance serves exactly one
    ``delivery_id`` / ``attempt_key`` pair, so every key passed in must equal ``expected_attempt_key``.
    """

    def __init__(self, journal: "Any", *, delivery_id: int, expected_attempt_key: str,
                 native_requested: bool, sequence: int):
        from .journal import Journal  # Lazy import to avoid an import cycle.

        if not isinstance(journal, Journal):
            raise GrantTransportStateError(
                "JournalTransportStore requires a bridge.journal.Journal (the SAME "
                "grant-binding transaction owner; no second database is opened)"
            )
        self._journal = journal
        self._delivery_id = int(delivery_id)
        self._expected_key = expected_attempt_key
        self._native_requested = bool(native_requested)
        self._sequence = int(sequence)
        self._claimed = False
        self._last_binding: "Optional[AttemptBinding]" = None

    def _require_bound_key(self, attempt_key: str) -> None:
        if attempt_key != self._expected_key:
            raise GrantTransportStateError(
                "JournalTransportStore served a key it is not bound to; refusing "
                "(this store backs exactly one grant delivery row)"
            )

    def claim(self, attempt_key: str, binding: "AttemptBinding", *,
              chosen: bool = True, require_no_unresolved: bool = True) -> ClaimResult:
        import time as _time
        from .journal import GrantBindingStateError, DeliveryError

        self._require_bound_key(attempt_key)
        if self._claimed:
            raise ClaimConflict(
                "this grant delivery row was already claimed in this process; a claim "
                "is one-shot (no re-claim)"
            )
        binding = binding.validate()
        # The claim is the INTENT row; confirm it validates now (the Journal's own unresolved and one-receipt gates).
        try:
            self._journal.read_validated_grant_for_publication(self._delivery_id)
            # A second claim or publish raises inside the Journal (tr_status already set).
            self._journal.record_transport_publication(
                self._delivery_id, attempt_key=attempt_key, sequence=self._sequence,
                native_requested=self._native_requested,
            )
        except (GrantBindingStateError, DeliveryError) as exc:
            raise OutcomeError(
                f"Journal refused the transport claim for delivery "
                f"{self._delivery_id}: {type(exc).__name__}: {exc}"
            ) from exc
        self._claimed = True
        self._last_binding = binding
        return ClaimResult(
            attempt_key=attempt_key, claimed=True, claimed_at=_time.time(),
            binding=binding,
        )

    def get_attempt(self, attempt_key: str) -> "Optional[AttemptRecord]":
        """Reread the committed deliveries row and reflect it as an AttemptRecord.

        The key, sequence and native-request flag are checked against the committed ``tr_*`` cells, so a drifted
        or foreign publication is refused rather than reflected as this attempt's state.
        """
        self._require_bound_key(attempt_key)
        status = self._journal.read_transport_status(self._delivery_id)
        if status is None or status.get("tr_status") is None:
            return None
        committed_key = status.get("tr_attempt_key")
        if committed_key != attempt_key or committed_key != self._expected_key:
            raise GrantTransportStateError(
                "the committed deliveries row's tr_attempt_key does not match this "
                f"store's bound key (row={committed_key!r}, expected="
                f"{self._expected_key!r}); refusing to reflect a drifted/foreign "
                "publication as this attempt"
            )
        committed_seq = status.get("tr_sequence")
        if committed_seq != self._sequence:
            raise GrantTransportStateError(
                f"the committed row's tr_sequence ({committed_seq!r}) does not match "
                f"this store's bound sequence ({self._sequence}); refusing (fail closed)"
            )
        committed_native = status.get("tr_native_requested")
        expected_native = 1 if self._native_requested else 0
        if committed_native != expected_native:
            raise GrantTransportStateError(
                f"the committed row's tr_native_requested ({committed_native!r}) does "
                f"not match this store's bound native_requested ({self._native_requested}); "
                "refusing (fail closed)"
            )
        tr_status = status["tr_status"]
        if tr_status == "published":
            outcome = None
        elif tr_status == "completed":
            outcome = AttemptOutcome.COMPLETED
        elif tr_status == "refused":
            outcome = AttemptOutcome.FAILED
        else:  # "ambiguous" or any future value: resolved-ambiguous.
            outcome = AttemptOutcome.AMBIGUOUS
        # Echo the binding captured at claim time (it carries this runner's run_token); the coordinator compares
        # it against its own live binding, not the grant's token-invariant stored one.
        return AttemptRecord(
            attempt_key=attempt_key,
            binding=self._last_binding,
            chosen=True,
            claimed_at=0.0,
            outcome=outcome,
            resolved_at=None,
            outcome_detail=status.get("tr_detail"),
        )

    def record_outcome(self, attempt_key: str, outcome: AttemptOutcome, *,
                       detail: Optional[str] = None) -> None:
        """Generic seam: record a terminal transport outcome with no native facts.

        For callers on the bare 3-method seam. Maps COMPLETED to delivered-in-memory and FAILED to no native effect.
        The coordinator prefers :meth:`record_transport_outcome`.
        """
        disposition = (
            NATIVE_DISPOSITION_DELIVERED_IN_MEMORY
            if outcome is AttemptOutcome.COMPLETED
            else NATIVE_DISPOSITION_NONE
        )
        self.record_transport_outcome(
            attempt_key, outcome,
            transport_completed=(outcome is AttemptOutcome.COMPLETED),
            native_disposition=disposition, native_facts=None, detail=detail,
        )

    def record_transport_outcome(
        self, attempt_key: str, outcome: AttemptOutcome, *,
        transport_completed: bool, native_disposition: str,
        native_facts: "Optional[dict]" = None, detail: Optional[str] = None,
    ) -> None:
        """Structured seam: record the terminal transport response on the same row.

        The AttemptOutcome (transport) is kept apart from the native disposition, which decides the delivery state:
        none or a gate refusal resolves FAILED, an uncertain call resolves AMBIGUOUS (blocks globally) and an exact
        measured delta resolves DELIVERED (in memory only).
        """
        from .journal import GrantBindingStateError, DeliveryError

        self._require_bound_key(attempt_key)
        if outcome not in (AttemptOutcome.COMPLETED, AttemptOutcome.FAILED):
            raise OutcomeError(
                f"JournalTransportStore records only COMPLETED/FAILED transport "
                f"outcomes, got {outcome!r}"
            )
        try:
            self._journal.record_transport_response(
                self._delivery_id, attempt_key=attempt_key,
                transport_completed=transport_completed,
                native_disposition=native_disposition,
                detail=detail, native_facts=native_facts,
            )
        except (GrantBindingStateError, DeliveryError) as exc:
            raise OutcomeError(
                f"Journal refused the terminal transport response for delivery "
                f"{self._delivery_id}: {type(exc).__name__}: {exc}"
            ) from exc
