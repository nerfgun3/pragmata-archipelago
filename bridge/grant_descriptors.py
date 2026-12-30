"""Grant descriptors and the shared file helpers of the native grant path.

A :class:`GrantDescriptor` is the fixed description of one native grant: the AP item id, the inventory resource
id, the quantity and the exact native call (``acquireInventoryItemMain`` with a ``nil`` options argument). It is
plain data and nothing here calls the game. The module also holds the bounded "family" table that maps a resource
id and quantity to a descriptor, the length-framing helper, the strict reader for the JSON files the Lua side
writes and the exclusive writer for the files this side publishes. Used by ``bridge.native_grant_transport`` and
``bridge.native_session_grant``.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from .allocation_attempts import AttemptBinding, AttemptOutcome, AttemptRecord, ClaimResult
from .snapshot_checks import is_strict_int, reject_duplicate_keys

__all__ = [
    "GRANT_DESCRIPTOR",
    "MAX_FILE_BYTES",
    "GrantAttemptStore",
    "GrantDescriptor",
    "GrantSchemaError",
    "grant_descriptor_for_item",
    "is_supported_grant_item",
]

# Cap on the bytes read from any grant file before JSON parsing; a larger file is refused, not decoded.
MAX_FILE_BYTES = 64 * 1024

# Bounds on string fields.
_FIELD_MIN_LEN = 1
_FIELD_MAX_LEN = 4096

# Descriptor method and parameter strings are bounded well below the file cap.
_DESC_STR_MAX_LEN = 1024

# Sequence numbers are exact integers in [1, 2**53], the range both sides can hold.
SEQUENCE_MIN = 1
SEQUENCE_MAX = 2 ** 53


# --- the legacy grant descriptors (data, never executed) ---

# The first descriptor: Lunafilament x100. The ids are independent values in separate id domains.
_FIXED_AP_ITEM_ID = 9900001
_FIXED_INVENTORY_RESOURCE_ID = 2227368435  # 0x84C2F1F3, Lunafilament
_FIXED_QUANTITY = 100

# The native method every grant calls, as strings. The Lua side resolves and calls it; this module only compares
# the strings.
_FIXED_METHOD_NAME = "acquireInventoryItemMain"
_FIXED_METHOD_PARAM_TYPES = (
    "System.UInt32",
    "System.Int32",
    "app.InventoryManager.AcquireItemOptions",
)
_FIXED_METHOD_RETURN_TYPE = "System.Void"

# The AcquireItemOptions argument is proposed as ``nil``; the proposal is untested (``options_tested = False``).
_FIXED_OPTIONS_PROPOSAL = "nil"
_FIXED_OPTIONS_TESTED = False


def _frozen_descriptor() -> "GrantDescriptor":
    return GrantDescriptor(
        ap_item_id=_FIXED_AP_ITEM_ID,
        inventory_resource_id=_FIXED_INVENTORY_RESOURCE_ID,
        quantity=_FIXED_QUANTITY,
        method_name=_FIXED_METHOD_NAME,
        method_param_types=_FIXED_METHOD_PARAM_TYPES,
        method_return_type=_FIXED_METHOD_RETURN_TYPE,
        options_proposal=_FIXED_OPTIONS_PROPOSAL,
        options_tested=_FIXED_OPTIONS_TESTED,
    )


class GrantSchemaError(RuntimeError):
    """A grant file or a grant request failed strict validation (size, JSON, types, bounds)."""


# --- strict JSON reading (untrusted files) ---


def _no_nonfinite(value: Any) -> Any:
    """``parse_constant`` hook rejecting the ``NaN``/``Infinity``/``-Infinity`` tokens."""
    raise GrantSchemaError(f"non-finite JSON number {value!r} refused")


def _reject_overflow_float(text: str) -> float:
    """``parse_float`` hook rejecting a numeric literal that overflows to +/-inf.

    ``parse_constant`` only sees the bare ``NaN``/``Infinity`` tokens; a literal such as ``1e400`` would otherwise
    silently become ``float('inf')``.
    """
    number = float(text)
    if not math.isfinite(number):
        raise GrantSchemaError(
            f"non-finite JSON number (overflowing literal {text!r}) refused"
        )
    return number


def read_capped_json(path: str) -> Optional[Any]:
    """Read ``path``, capping bytes before parsing; return the decoded value.

    Returns ``None`` only for a missing or empty file (the caller is polling). Raises :class:`GrantSchemaError` on
    oversize, bad UTF-8, invalid JSON, duplicate keys, non-finite numbers or excessive nesting. The cap applies to the
    raw bytes, so an oversize file is never parsed.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    if not raw:
        return None
    if len(raw) > MAX_FILE_BYTES:
        raise GrantSchemaError(
            f"grant file {path!r} exceeds {MAX_FILE_BYTES} bytes; refusing to parse"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GrantSchemaError(
            f"grant file {path!r} is not valid UTF-8"
        ) from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=lambda pairs: reject_duplicate_keys(pairs, GrantSchemaError),
            parse_constant=_no_nonfinite,
            parse_float=_reject_overflow_float,
        )
    except json.JSONDecodeError as exc:
        raise GrantSchemaError(
            f"grant file {path!r} is not valid JSON: {exc}"
        ) from exc
    except RecursionError as exc:
        # Deep nesting exhausts the decoder's recursion before a JSONDecodeError can be raised.
        raise GrantSchemaError(
            f"grant file {path!r} is too deeply nested to parse safely; refusing"
        ) from exc


def _require_bounded_string(
    data: Mapping[str, Any], key: str, where: str, *, max_len: int = _FIELD_MAX_LEN
) -> str:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, str):
        raise GrantSchemaError(f"{where}: {key!r} must be a string")
    if len(value) < _FIELD_MIN_LEN:
        raise GrantSchemaError(f"{where}: {key!r} must be non-empty")
    if len(value) > max_len:
        raise GrantSchemaError(f"{where}: {key!r} exceeds {max_len} chars")
    return value


def _require_exact_int(data: Mapping[str, Any], key: str, where: str, expected: int) -> int:
    value = data.get(key)
    if not is_strict_int(value):
        raise GrantSchemaError(f"{where}: {key!r} must be an int")
    if value != expected:
        raise GrantSchemaError(
            f"{where}: {key!r} must be exactly {expected}, got {value!r}"
        )
    return value


# --- the fixed grant descriptor value type ---


@dataclass(frozen=True)
class GrantDescriptor:
    """The fixed direct-ID grant descriptor, carried as data.

    Every field is immutable. The method name and parameter list are strings compared for equality; they are never
    resolved or called here.
    """

    ap_item_id: int
    inventory_resource_id: int
    quantity: int
    method_name: str
    method_param_types: tuple[str, ...]
    method_return_type: str
    options_proposal: str
    options_tested: bool

    def to_record(self) -> dict[str, Any]:
        """The JSON-serialisable descriptor sub-record embedded in the request.

        ``method_param_types`` is the one JSON array in this protocol: a fixed list of type-name strings.
        """
        return {
            "ap_item_id": self.ap_item_id,
            "inventory_resource_id": self.inventory_resource_id,
            "quantity": self.quantity,
            "method_name": self.method_name,
            "method_param_types": list(self.method_param_types),
            "method_return_type": self.method_return_type,
            "options_proposal": self.options_proposal,
            "options_tested": self.options_tested,
        }

    def binding_segment(self) -> str:
        """A canonical, length-framed, domain-separated encoding of the whole descriptor.

        Every field carries its UTF-8 byte length (Lua ``#`` parity), so no field content can shift a boundary.
        The Journal's grant binding and the transport's key binding embed it; the Lua side re-derives the same bytes.
        """
        parts = [
            _DESC_SCHEME,
            f"|ap={self.ap_item_id}",
            f"|inv={self.inventory_resource_id}",
            f"|qty={self.quantity}",
            framed_tag("meth", self.method_name),
            # Count plus length-prefixed elements, so a reorder or boundary shift changes the bytes.
            f"|nparams={len(self.method_param_types)}",
        ]
        for pt in self.method_param_types:
            parts.append(framed_tag("pt", pt))
        parts.append(framed_tag("ret", self.method_return_type))
        parts.append(framed_tag("opt", self.options_proposal))
        parts.append(f"|opttested={'1' if self.options_tested else '0'}")
        return "".join(parts)

    @classmethod
    def validate_record(cls, data: Any, where: str) -> "GrantDescriptor":
        """Strictly validate a decoded descriptor sub-record and return the matching descriptor.

        The record is looked up by ``ap_item_id`` and must match it exactly, with ``options_tested`` strictly
        ``False``. Any deviation raises :class:`GrantSchemaError`.
        """
        if not isinstance(data, dict):
            raise GrantSchemaError(f"{where}: descriptor must be a JSON object")
        fixed = grant_descriptor_for_item(data.get("ap_item_id"))
        allowed = {
            "ap_item_id", "inventory_resource_id", "quantity", "method_name",
            "method_param_types", "method_return_type", "options_proposal",
            "options_tested",
        }
        extra = set(data.keys()) - allowed
        if extra:
            raise GrantSchemaError(
                f"{where}: descriptor has unexpected field(s): {', '.join(sorted(extra))}"
            )
        _require_exact_int(data, "ap_item_id", where, fixed.ap_item_id)
        _require_exact_int(data, "inventory_resource_id", where, fixed.inventory_resource_id)
        _require_exact_int(data, "quantity", where, fixed.quantity)
        meth = _require_bounded_string(data, "method_name", where, max_len=_DESC_STR_MAX_LEN)
        if meth != fixed.method_name:
            raise GrantSchemaError(
                f"{where}: method_name must be {fixed.method_name!r}, got {meth!r}"
            )
        ret = _require_bounded_string(data, "method_return_type", where, max_len=_DESC_STR_MAX_LEN)
        if ret != fixed.method_return_type:
            raise GrantSchemaError(
                f"{where}: method_return_type must be {fixed.method_return_type!r}"
            )
        params = data.get("method_param_types")
        if not isinstance(params, list):
            raise GrantSchemaError(f"{where}: method_param_types must be a list")
        if len(params) != len(fixed.method_param_types):
            raise GrantSchemaError(
                f"{where}: method_param_types must have exactly "
                f"{len(fixed.method_param_types)} entries"
            )
        for idx, (got, want) in enumerate(zip(params, fixed.method_param_types)):
            if isinstance(got, bool) or not isinstance(got, str):
                raise GrantSchemaError(
                    f"{where}: method_param_types[{idx}] must be a string"
                )
            if len(got) > _DESC_STR_MAX_LEN:
                raise GrantSchemaError(
                    f"{where}: method_param_types[{idx}] exceeds {_DESC_STR_MAX_LEN} chars"
                )
            if got != want:
                raise GrantSchemaError(
                    f"{where}: method_param_types[{idx}] must be {want!r}, got {got!r}"
                )
        opt = _require_bounded_string(data, "options_proposal", where, max_len=_DESC_STR_MAX_LEN)
        if opt != fixed.options_proposal:
            raise GrantSchemaError(
                f"{where}: options_proposal must be {fixed.options_proposal!r}"
            )
        # options_tested must be present and strictly False: a record claiming the proposal was tested is refused.
        if "options_tested" not in data:
            raise GrantSchemaError(
                f"{where}: options_tested must be present (and false; the proposal is untested)"
            )
        if data["options_tested"] is not False:
            raise GrantSchemaError(
                f"{where}: options_tested must be the strict boolean false "
                "(the nil-options proposal remains untested)"
            )
        return fixed


# The frozen Lunafilament descriptor.
GRANT_DESCRIPTOR: GrantDescriptor = _frozen_descriptor()

# The second legacy descriptor: Upgrade Components x1.
UPGRADE_COMPONENT_DESCRIPTOR = GrantDescriptor(
    ap_item_id=9900002, inventory_resource_id=187746965, quantity=1,
    method_name=_FIXED_METHOD_NAME, method_param_types=_FIXED_METHOD_PARAM_TYPES,
    method_return_type=_FIXED_METHOD_RETURN_TYPE,
    options_proposal=_FIXED_OPTIONS_PROPOSAL, options_tested=False,
)
SUPPORTED_GRANT_ITEM_IDS = frozenset((9900001, 9900002))


# --- grant families (bounded resource table; mirrors the Lua RESOURCE table) ---
FAMILY_PROVEN = "proven"
FAMILY_PROVEN_RESOURCE = "proven_resource"
FAMILY_INVENTORY_RESOURCE = "inventory_resource"
GRANT_FAMILIES = frozenset((FAMILY_PROVEN, FAMILY_PROVEN_RESOURCE, FAMILY_INVENTORY_RESOURCE))
# inventory_resource_id -> (family, max_qty). "proven" is the two legacy descriptors only.
FAMILY_RESOURCE_TABLE: dict = {
    2227368435: (FAMILY_PROVEN_RESOURCE, 2500),    # Lunafilament
    187746965: (FAMILY_PROVEN_RESOURCE, 10),       # Upgrade Components
    2107318115: (FAMILY_INVENTORY_RESOURCE, 2),    # Pure Lunum
    701076331: (FAMILY_INVENTORY_RESOURCE, 1),     # Cabin Coin
}
# Synthetic, self-describing ap_item_id for non-legacy grants:
# FAMILY_AP_BASE + resource_id * FAMILY_QTY_SPAN + quantity (Lua decodes the same way).
FAMILY_AP_BASE = 1 << 45
FAMILY_QTY_SPAN = 4096


def family_ap_item_id(resource_id: int, quantity: int) -> int:
    return FAMILY_AP_BASE + resource_id * FAMILY_QTY_SPAN + quantity


def family_for_descriptor(descriptor: "GrantDescriptor") -> str:
    """The authorization family a descriptor needs (``proven`` for the two legacy ones)."""
    if descriptor.ap_item_id in SUPPORTED_GRANT_ITEM_IDS:
        return FAMILY_PROVEN
    return FAMILY_RESOURCE_TABLE[descriptor.inventory_resource_id][0]


def family_descriptor(resource_id: int, quantity: int) -> GrantDescriptor:
    """A bounded family descriptor for (resource, quantity), else GrantSchemaError."""
    entry = FAMILY_RESOURCE_TABLE.get(resource_id) if type(resource_id) is int else None
    if entry is None:
        raise GrantSchemaError(f"resource {resource_id!r} is not in the family table")
    if type(quantity) is not int or not 1 <= quantity <= entry[1]:
        raise GrantSchemaError(
            f"quantity {quantity!r} outside [1, {entry[1]}] for resource {resource_id}")
    return GrantDescriptor(
        ap_item_id=family_ap_item_id(resource_id, quantity), inventory_resource_id=resource_id,
        quantity=quantity, method_name=_FIXED_METHOD_NAME,
        method_param_types=_FIXED_METHOD_PARAM_TYPES, method_return_type=_FIXED_METHOD_RETURN_TYPE,
        options_proposal=_FIXED_OPTIONS_PROPOSAL, options_tested=False,
    )


def is_supported_grant_item(item_id: Any) -> bool:
    """True for the two legacy ids or a well-formed, in-bounds family id."""
    try:
        grant_descriptor_for_item(item_id)
        return True
    except GrantSchemaError:
        return False


def grant_descriptor_for_item(item_id: int) -> GrantDescriptor:
    """Select a complete immutable grant, never an arbitrary inventory ID/amount."""
    # Extended bands (2^46 key items, 2^47 perks, 2^48 weapons) live in bridge.native_session_grant, which imports
    # this module, so import it lazily.
    from .native_session_grant import extended_descriptor_for_item, is_extended_item
    if is_extended_item(item_id):
        return extended_descriptor_for_item(item_id)
    if type(item_id) is int and item_id >= FAMILY_AP_BASE:
        off = item_id - FAMILY_AP_BASE
        return family_descriptor(off // FAMILY_QTY_SPAN, off % FAMILY_QTY_SPAN)
    if type(item_id) is not int or item_id not in SUPPORTED_GRANT_ITEM_IDS:
        raise GrantSchemaError(f"unsupported native grant AP item: {item_id!r}")
    return GRANT_DESCRIPTOR if item_id == 9900001 else UPGRADE_COMPONENT_DESCRIPTOR



# --- canonical length framing ---

# Domain tag of the descriptor binding segment. It is stored in the Journal (gb_descriptor_segment): never change it.
_DESC_SCHEME = "pragmata.grantdesc.v1"


def framed_tag(tag: str, value: str) -> str:
    """One length-framed field, ``|<tag>#<byte-length>:<value>``.

    The length is the UTF-8 byte count, so a delimiter inside the value cannot shift
    a field boundary, and the Lua side frames the same way.
    """
    return f"|{tag}#{len(value.encode('utf-8'))}:{value}"


# --- atomic write ---


class PublishCollision(RuntimeError):
    """The target already existed: the exclusive create lost the race (no clobber)."""


def exclusive_write_json(directory: str, filename: str, record: Mapping[str, Any]) -> str:
    """Write ``record`` as JSON via exclusive creation, never clobbering an existing file.

    Uses ``O_CREAT | O_EXCL`` so an earlier or concurrent writer wins and this call raises :class:`PublishCollision`
    without touching its bytes (no temp file and ``os.replace``, which would clobber a race winner). The create is
    atomic but the write is not: a crash can leave a partial file, which the strict reader rejects, and a failed write
    is never unlinked, so a crashed publish cannot be retried into a clean slot. The caller treats such a failure as
    spent or ambiguous.
    """
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, filename)
    text = json.dumps(record, sort_keys=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(target, flags, 0o644)
    except FileExistsError as exc:
        raise PublishCollision(
            f"publication target {target!r} already exists; refusing to clobber a "
            "race winner"
        ) from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    return target


@runtime_checkable
class GrantAttemptStore(Protocol):
    """The three-method durable store a grant transport claims its one-shot attempt through.

    ``bridge.allocation_attempts.AttemptLedger`` and the journal-backed store in ``bridge.native_grant_transport``
    satisfy it. ``claim`` takes the exclusive one-shot claim for ``attempt_key``; with ``require_no_unresolved=True``
    it must refuse, in one write transaction, while any attempt is claimed but unresolved or ambiguous (a refusal
    raises). ``get_attempt`` rereads the committed row. ``record_outcome`` is write-once: a second write for the
    same key must raise.
    """

    def claim(
        self,
        attempt_key: str,
        binding: AttemptBinding,
        *,
        chosen: bool = ...,
        require_no_unresolved: bool = ...,
    ) -> ClaimResult: ...

    def get_attempt(self, attempt_key: str) -> Optional[AttemptRecord]: ...

    def record_outcome(
        self, attempt_key: str, outcome: AttemptOutcome, *, detail: Optional[str] = ...
    ) -> None: ...
