"""Run-token envelope and the runner hello of the native grant transport.

Shared by the transport coordinator (``bridge.native_grant_transport``), the session coordinator
(``bridge.native_session_grant``), the grant binding (``bridge.grant_binding``) and the in-game runner:

  * ``build_run_envelope`` / ``parse_run_envelope`` / ``run_token_binds_runner`` carry the run label and the
    runner identity inside the attempt binding's ``run_token``, framed like ``lua/delivery/canonical_envelope.lua``;
  * ``RunnerHello`` validates the hello file the runner publishes before a session starts.

Every file read here is untrusted, so types, bounds and the protocol version are checked exactly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .snapshot_checks import is_strict_int

__all__ = [
    "MailboxError",
    "MailboxSchemaError",
    "MailboxStateError",
    "PROTOCOL_KIND",
    "PROTOCOL_VERSION",
    "RunnerHello",
    "build_run_envelope",
    "parse_run_envelope",
    "run_token_binds_runner",
    "utf8_length",
]

# The hello's ``kind`` and ``protocol_version``, identical to the Lua side; anything else is refused.
PROTOCOL_KIND = "allocation_dry_run"
PROTOCOL_VERSION = 2

# String field bounds (same as the Lua side and the attempt binding).
_FIELD_MIN_LEN = 1
_FIELD_MAX_LEN = 4096

# Sequence bound: an int in [1, 2**53], the exact-integer range on both sides.
_SEQ_MIN = 1
_SEQ_MAX = 2 ** 53


class MailboxError(RuntimeError):
    """Base class for all mailbox-coordinator errors."""


class MailboxSchemaError(MailboxError):
    """A mailbox file failed strict validation (size, JSON, types, bounds)."""


class MailboxStateError(MailboxError):
    """A protocol-ordering or state invariant was violated (e.g. an empty or oversize run-token field)."""


# Length prefixes count UTF-8 bytes, like Lua's ``#``. Counting code points (``len()``) would frame non-ASCII
# fields shorter than Lua does, the digests would diverge and a genuine handshake would be refused.
def utf8_length(value: str) -> int:
    """UTF-8 byte length of ``value``, matching Lua's ``#`` on the decoded string."""
    return len(value.encode("utf-8"))


# The attempt binding has no runner column, so the runner identity (runner_id, runner_token, build_id) and the
# run label travel inside ``run_token`` as one length-prefixed envelope. Binding is decided by a complete parse
# of the whole string, anchored at both ends, so a run_token parses to at most one identity tuple and no field
# content can forge another. A suffix match would be unsafe: a field value containing a complete tag would make
# the token end with that inner tag and bind two identities.
_RUNENV_SCHEME = "pragmata.runenv.v2"

# The four envelope fields in their fixed order; any other order or tag does not parse.
#   run: the caller's run label (e.g. ``run/<seed>``)
#   rid, tok, bld: the runner id, per-instance runner token and build id announced in the hello
_RUNENV_FIELDS = ("run", "rid", "tok", "bld")


def _runenv_field(tag: str, value: str) -> str:
    """One envelope field, ``|<tag>=<byte-length>:<value>``; a delimiter inside ``value`` is counted, never matched."""
    return f"|{tag}={utf8_length(value)}:{value}"


def build_run_envelope(run_label: str, runner_id: str, runner_token: str,
                        build_id: str) -> str:
    """Build the canonical run-token envelope for the run and runner identity.

    Format (one line, no whitespace)::

        pragmata.runenv.v2|run=<n0>:<run_label>|rid=<n1>:<runner_id>|tok=<n2>:<runner_token>|bld=<n3>:<build_id>

    where each ``<n>`` is the UTF-8 byte length of the field after it. This is the whole ``run_token``.
    """
    for name, value in (("run_label", run_label), ("runner_id", runner_id),
                        ("runner_token", runner_token), ("build_id", build_id)):
        if isinstance(value, bool) or not isinstance(value, str) or not value:
            raise MailboxStateError(f"{name} must be a non-empty string")
        if len(value) > _FIELD_MAX_LEN:
            raise MailboxStateError(f"{name} exceeds {_FIELD_MAX_LEN} chars")
    return (
        f"{_RUNENV_SCHEME}"
        f"{_runenv_field('run', run_label)}"
        f"{_runenv_field('rid', runner_id)}"
        f"{_runenv_field('tok', runner_token)}"
        f"{_runenv_field('bld', build_id)}"
    )


def parse_run_envelope(run_token: str) -> Optional[dict[str, str]]:
    """Parse ``run_token`` as a canonical envelope, returning ``{"run", "rid", "tok", "bld"}`` or ``None``.

    The whole string must be the scheme prefix, then the four fields in order (``|<tag>=``, a canonical decimal
    byte length, ``:``, that many bytes of valid UTF-8), then the end. Anything else (bad order, zero-padded or
    overrunning length, leftover bytes) gives ``None``. The string is consumed left to right over its bytes, so
    an inner envelope inside a field stays opaque.
    """
    if not isinstance(run_token, str):
        return None
    # Parse over bytes: a value slice is taken by byte offset, and decoding it fails if the length splits a
    # multi-byte sequence.
    buf = run_token.encode("utf-8")
    scheme = _RUNENV_SCHEME.encode("ascii")
    if not buf.startswith(scheme):
        return None
    pos = len(scheme)
    n = len(buf)
    out: dict[str, str] = {}
    for tag in _RUNENV_FIELDS:
        prefix = b"|" + tag.encode("ascii") + b"="
        if buf[pos:pos + len(prefix)] != prefix:
            return None
        pos += len(prefix)
        # Canonical decimal only (no sign, no leading zero), so the envelope has exactly one encoding.
        digits_start = pos
        while pos < n and 0x30 <= buf[pos] <= 0x39:
            pos += 1
        digit_bytes = buf[digits_start:pos]
        if not digit_bytes:
            return None
        if len(digit_bytes) > 1 and digit_bytes[0] == 0x30:
            return None  # zero-padded
        length = int(digit_bytes.decode("ascii"))
        if pos >= n or buf[pos] != 0x3A:  # ord(":")
            return None
        pos += 1
        value_end = pos + length
        if value_end > n:
            return None  # length overruns the buffer
        value_bytes = buf[pos:value_end]
        try:
            value = value_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        # Rejects a slice that decoded only because it was valid UTF-8 at a wrong boundary.
        if utf8_length(value) != length:
            return None
        out[tag] = value
        pos = value_end
    # The envelope must consume the whole string; this also forbids a trailing forged tag.
    if pos != n:
        return None
    return out


def run_token_binds_runner(run_token: str, runner_id: str, runner_token: str,
                            build_id: str) -> bool:
    """True iff the whole ``run_token`` is a canonical envelope (see :func:`parse_run_envelope`) naming this runner.

    The parsed ``rid`` / ``tok`` / ``bld`` must equal ``runner_id`` / ``runner_token`` / ``build_id`` exactly.
    """
    if not isinstance(run_token, str):
        return False
    for name, value in (("runner_id", runner_id), ("runner_token", runner_token),
                        ("build_id", build_id)):
        if isinstance(value, bool) or not isinstance(value, str) or not value:
            raise MailboxStateError(f"{name} must be a non-empty string")
    parsed = parse_run_envelope(run_token)
    if parsed is None:
        return False
    return (
        parsed["rid"] == runner_id
        and parsed["tok"] == runner_token
        and parsed["bld"] == build_id
    )


def _require_bounded_string(data: Mapping[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, str):
        raise MailboxSchemaError(f"{where}: {key!r} must be a string")
    if len(value) < _FIELD_MIN_LEN:
        raise MailboxSchemaError(f"{where}: {key!r} must be non-empty")
    if len(value) > _FIELD_MAX_LEN:
        raise MailboxSchemaError(f"{where}: {key!r} exceeds {_FIELD_MAX_LEN} chars")
    return value


def _require_sequence(data: Mapping[str, Any], key: str, where: str) -> int:
    value = data.get(key)
    if not is_strict_int(value):
        raise MailboxSchemaError(f"{where}: {key!r} must be an int")
    if value < _SEQ_MIN or value > _SEQ_MAX:
        raise MailboxSchemaError(
            f"{where}: {key!r} must be in [{_SEQ_MIN}, {_SEQ_MAX}]"
        )
    return value


def _check_optional_timestamp(data: Mapping[str, Any], key: str, where: str) -> Any:
    """A timestamp is advisory: a finite number, a string or absent. It never authenticates freshness."""
    if key not in data:
        return None
    value = data[key]
    if value is None:
        return None
    if isinstance(value, bool):
        raise MailboxSchemaError(f"{where}: {key!r} must be a number or string, not a bool")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise MailboxSchemaError(f"{where}: {key!r} must be a finite number")
        return value
    if isinstance(value, str):
        return value
    raise MailboxSchemaError(f"{where}: {key!r} must be a number, string, or null")


@dataclass(frozen=True)
class RunnerHello:
    """A validated runner hello: runner id, per-instance token, build id and a sequenced ``observations`` list.

    The ``timestamp`` is advisory only.
    """

    protocol_version: int
    runner_id: str
    runner_token: str
    build_id: str
    sequence: int
    observations: tuple[Any, ...]
    timestamp: Any = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @classmethod
    def validate(cls, data: Any) -> "RunnerHello":
        """Strictly validate a decoded hello blob. Raises :class:`MailboxSchemaError`."""
        if not isinstance(data, dict):
            raise MailboxSchemaError("hello root must be a JSON object")
        kind = data.get("kind")
        if kind != PROTOCOL_KIND:
            raise MailboxSchemaError(
                f"hello kind must be {PROTOCOL_KIND!r}, got {kind!r}"
            )
        # ``True == 1`` in Python, so a JSON ``true`` would pass a bare version comparison; is_strict_int rejects it.
        version = data.get("protocol_version")
        if not is_strict_int(version):
            raise MailboxSchemaError(
                f"hello protocol_version must be an int, got {version!r}"
            )
        if version != PROTOCOL_VERSION:
            raise MailboxSchemaError(
                f"hello protocol_version must be {PROTOCOL_VERSION!r}, got {version!r}"
            )
        role = data.get("role")
        if role != "hello":
            raise MailboxSchemaError(f"hello role must be 'hello', got {role!r}")
        runner_id = _require_bounded_string(data, "runner_id", "hello")
        runner_token = _require_bounded_string(data, "runner_token", "hello")
        build_id = _require_bounded_string(data, "build_id", "hello")
        sequence = _require_sequence(data, "sequence", "hello")
        observations = data.get("observations")
        if not isinstance(observations, list):
            raise MailboxSchemaError("hello.observations must be a list")
        if len(observations) > 4096:
            raise MailboxSchemaError("hello.observations is unreasonably long")
        # Strictly increasing sequences refuse a replayed or scrambled observation block.
        last_seq: Optional[int] = None
        norm_obs: list[dict[str, Any]] = []
        for idx, obs in enumerate(observations):
            w = f"hello.observations[{idx}]"
            if not isinstance(obs, dict):
                raise MailboxSchemaError(f"{w}: must be an object")
            oseq = _require_sequence(obs, "sequence", w)
            if last_seq is not None and oseq <= last_seq:
                raise MailboxSchemaError(
                    f"{w}: sequence {oseq} not strictly greater than previous {last_seq}"
                )
            last_seq = oseq
            note = obs.get("note")
            if note is not None and (isinstance(note, bool) or not isinstance(note, str)
                                     or len(note) > _FIELD_MAX_LEN):
                raise MailboxSchemaError(f"{w}: 'note' must be a bounded string or null")
            norm_obs.append({"sequence": oseq, "note": note})
        timestamp = _check_optional_timestamp(data, "timestamp", "hello")
        return cls(
            protocol_version=version,
            runner_id=runner_id,
            runner_token=runner_token,
            build_id=build_id,
            sequence=sequence,
            observations=tuple(norm_obs),
            timestamp=timestamp,
            raw=data,
        )
