"""Reward metadata contract validator (pure, non-executing).

It checks already-captured, read-only declared metadata for the three native signatures the first-reward
candidate (100 Lunafilament, AP item ``9900001``, inventory resource ``0x84C2F1F3``) depends on:

  * ``app.AcquisitionItemInfo..ctor(System.UInt32, System.Int32) -> System.Void``, nonstatic, one of several
    ``.ctor`` overloads that must be present, complete and unambiguous among the others;
  * ``app.InventoryManager.acquireItem(app.AcquisitionItemInfo, app.InventoryManager.AcquireItemOptions)``;
  * ``app.SaveDataManager.get_IsBusy() -> System.Boolean``, nonstatic.

It is pure: it touches no game, socket, journal or file. ``match_ok`` only means the signatures were present
and unambiguous in the blob; it is evidence, not authorization (``authorizes`` is always ``False``).
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Any, Mapping, Optional

__all__ = [
    "CONTRACT_VERSION",
    "CANDIDATE_AP_ITEM_ID",
    "CANDIDATE_INVENTORY_RESOURCE_ID",
    "CANDIDATE_QUANTITY",
    "CANDIDATE_GAME_ID",
    "RewardContractError",
    "SignatureStatus",
    "RequiredSignature",
    "SignatureFinding",
    "RewardContractEvidence",
    "REQUIRED_SIGNATURES",
    "validate_signature_record",
    "validate_reward_metadata",
]

# Bumped on a breaking change to the evidence shape or the required-signature set.
CONTRACT_VERSION = 1

# The candidate first-reward grant, recorded as context only.
CANDIDATE_AP_ITEM_ID = 9900001
CANDIDATE_INVENTORY_RESOURCE_ID = 2227368435  # 0x84C2F1F3, Lunafilament
CANDIDATE_QUANTITY = 100
CANDIDATE_GAME_ID = 0x84C2F1F3  # same value as the inventory resource id


class RewardContractError(ValueError):
    """Programmer misuse: the top-level blob is not a mapping.

    A malformed, incomplete or ambiguous signature record is a rejection in the returned evidence instead.
    """


class SignatureStatus(str, enum.Enum):
    """Per-signature outcome: ``MATCH`` means exactly one complete overload matches; every other value rejects."""

    MATCH = "match"
    MISSING_RECORD = "missing_record"          # record key absent or not a mapping
    NOT_FOUND = "not_found"                      # status != found, or no overloads
    UNREADABLE = "unreadable"                    # metadata flagged unreadable
    TRUNCATED = "truncated"                      # metadata flagged truncated, cyclic or read error
    INCOMPLETE = "incomplete"                    # a candidate overload has unknown or incomplete params
    MALFORMED = "malformed"                      # structurally bad overload entries
    NO_MATCHING_OVERLOAD = "no_matching_overload"  # nothing matches the required signature
    AMBIGUOUS = "ambiguous"                      # two or more overloads match


@dataclasses.dataclass(frozen=True)
class RequiredSignature:
    """One declared signature, matched exactly (``param_types`` is ordered); ``key`` names its record in the blob."""

    key: str
    label: str
    type_name: str
    method_name: str
    declaring_type: str
    is_static: bool
    param_types: tuple[str, ...]
    return_type: str

    @property
    def param_count(self) -> int:
        return len(self.param_types)


# The three required declared signatures. Order is reporting order.
REQUIRED_SIGNATURES: tuple[RequiredSignature, ...] = (
    RequiredSignature(
        key="acquisition_item_info_ctor",
        label="app.AcquisitionItemInfo..ctor(UInt32,Int32)",
        type_name="app.AcquisitionItemInfo",
        method_name=".ctor",
        declaring_type="app.AcquisitionItemInfo",
        is_static=False,
        param_types=("System.UInt32", "System.Int32"),
        return_type="System.Void",
    ),
    RequiredSignature(
        key="inventory_manager_acquire_item",
        label="app.InventoryManager.acquireItem(AcquisitionItemInfo,AcquireItemOptions)",
        type_name="app.InventoryManager",
        method_name="acquireItem",
        declaring_type="app.InventoryManager",
        is_static=False,
        param_types=(
            "app.AcquisitionItemInfo",
            "app.InventoryManager.AcquireItemOptions",
        ),
        return_type="System.Void",
    ),
    RequiredSignature(
        key="save_data_manager_get_is_busy",
        label="app.SaveDataManager.get_IsBusy()->Boolean",
        type_name="app.SaveDataManager",
        method_name="get_IsBusy",
        declaring_type="app.SaveDataManager",
        is_static=False,
        param_types=(),
        return_type="System.Boolean",
    ),
)


@dataclasses.dataclass(frozen=True)
class SignatureFinding:
    """Result of checking one :class:`RequiredSignature` against its record."""

    key: str
    label: str
    status: SignatureStatus
    detail: str
    # The declared signature that matched (None unless status == MATCH).
    matched_declaring_type: Optional[str] = None
    matched_param_types: Optional[tuple[str, ...]] = None
    matched_return_type: Optional[str] = None
    matched_is_static: Optional[bool] = None

    @property
    def ok(self) -> bool:
        return self.status is SignatureStatus.MATCH


@dataclasses.dataclass(frozen=True)
class RewardContractEvidence:
    """Non-authorizing evidence: ``match_ok`` is True iff every required signature matched.

    ``authorizes`` is fixed to False; a match is not permission to construct, acquire or grant.
    """

    contract_version: int
    match_ok: bool
    findings: tuple[SignatureFinding, ...]
    candidate_ap_item_id: int
    candidate_inventory_resource_id: int
    candidate_quantity: int
    # fixed disclaimers
    authorizes: bool
    non_authorizing_notes: tuple[str, ...]

    @property
    def rejected(self) -> tuple[SignatureFinding, ...]:
        """Findings that are not a clean match."""
        return tuple(f for f in self.findings if not f.ok)

    def finding(self, key: str) -> SignatureFinding:
        for f in self.findings:
            if f.key == key:
                return f
        raise KeyError(key)


# Attached to every descriptor: what a positive match does not prove.
_NON_AUTHORIZING_NOTES: tuple[str, ...] = (
    "match_ok reflects ONLY declared metadata signature agreement; it is not a grant.",
    "Does NOT validate null/absent AcquireItemOptions safety.",
    "Does NOT validate allocation or constructor semantics.",
    "Does NOT validate a safe execution / game-update context.",
    "Does NOT validate save identity, save-busy state, or save persistence.",
    "Reads NO value; proves no field is populated, stable, or unique.",
    "No construction, acquire, engine API, SDK, mailbox, network, or delivery is performed or authorized.",
)


# Strict type helpers: never coerce; bool is not an int here.

def _is_strict_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value: Any) -> bool:
    return isinstance(value, str)


def _as_str_list(value: Any) -> Optional[list[str]]:
    """Return a list[str] copy if value is a list/tuple of plain str, else None."""
    if not isinstance(value, (list, tuple)):
        return None
    out: list[str] = []
    for item in value:
        if not _is_str(item):
            return None
        out.append(item)
    return out


def _overload_matches(
    ov: Mapping[str, Any], req: RequiredSignature
) -> tuple[bool, Optional[str]]:
    """Check one declared overload against ``req``; return ``(matched, incompleteness_reason)``.

    ``(False, reason)`` means the overload could be the target but its parameter metadata is incomplete or
    unknown; the caller reports that as ``INCOMPLETE`` instead of ignoring it.
    """
    name = ov.get("name")
    declaring = ov.get("declaring_type")
    return_type = ov.get("return_type")
    is_static = ov.get("is_static")

    # A wrong Python type here is "not a match"; the caller's MALFORMED pre-scan catches bad entries first.
    if not (_is_str(name) and _is_str(declaring) and _is_str(return_type)):
        return (False, None)
    if not _is_strict_bool(is_static):
        return (False, None)

    if name != req.method_name:
        return (False, None)
    if declaring != req.declaring_type:
        return (False, None)
    if is_static != req.is_static:
        return (False, None)
    if return_type != req.return_type:
        return (False, None)

    # The parameters must be known and complete before this counts as a match; do not guess.
    param_count_known = ov.get("param_count_known")
    param_types_complete = ov.get("param_types_complete")
    if not _is_strict_bool(param_count_known) or not _is_strict_bool(
        param_types_complete
    ):
        return (False, "param completeness flags are not booleans")
    if not param_count_known:
        return (False, "param_count_known is false (truncated parameters)")
    if not param_types_complete:
        return (False, "param_types_complete is false (truncated parameters)")

    param_types = _as_str_list(ov.get("param_types"))
    if param_types is None:
        return (False, "param_types is not a list of type-name strings")

    # A declared param_count must agree with the list length (a truncated list can carry a "complete" flag).
    declared_count = ov.get("param_count")
    if declared_count is not None:
        if not _is_strict_int(declared_count):
            return (False, "param_count is not an integer")
        if declared_count != len(param_types):
            return (False, "param_count disagrees with param_types length")

    if tuple(param_types) != req.param_types:
        return (False, None)

    return (True, None)


def _well_formed_overload(ov: Any) -> bool:
    """True if the overload is a mapping with a string ``name`` and ``declaring_type``."""
    if not isinstance(ov, Mapping):
        return False
    return _is_str(ov.get("name")) and _is_str(ov.get("declaring_type"))


def validate_signature_record(
    record: Any, req: RequiredSignature
) -> SignatureFinding:
    """Validate one declared-metadata record against one required signature.

    Never raises for bad data; a bad record is a rejected :class:`SignatureFinding`.
    """
    if not isinstance(record, Mapping):
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.MISSING_RECORD,
            detail="record is absent or not a mapping",
        )

    # Each readability and truncation flag must be present and strictly ``False``. A missing or non-bool flag
    # is what a truncated capture leaves behind, so it is never treated as clean.
    for flag in ("any_method_name_unreadable", "any_methods_unreadable"):
        present = flag in record
        value = record.get(flag)
        if value is True:
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.UNREADABLE,
                detail=f"metadata flags {flag}",
            )
        if not present or not _is_strict_bool(value):
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.UNREADABLE,
                detail=(
                    f"clean-capture safety flag {flag!r} is not an explicit "
                    f"boolean False ({'absent' if not present else repr(value)}); "
                    "a readable capture is unproven"
                ),
            )
    for flag in (
        "parent_chain_truncated",
        "total_truncated",
        "parent_cycle_detected",
        "parent_read_error",
    ):
        present = flag in record
        value = record.get(flag)
        if value is True:
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.TRUNCATED,
                detail=f"metadata flags {flag}",
            )
        if not present or not _is_strict_bool(value):
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.TRUNCATED,
                detail=(
                    f"clean-capture safety flag {flag!r} is not an explicit "
                    f"boolean False ({'absent' if not present else repr(value)}); "
                    "an untruncated capture is unproven"
                ),
            )

    # ``type_name`` and ``want_method`` are required: a record without them, or with the wrong ones, cannot be
    # trusted to be the slot we asked about.
    rec_type = record.get("type_name")
    rec_want = record.get("want_method")
    if rec_type != req.type_name:
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.MALFORMED,
            detail=(
                f"record type_name {rec_type!r} != expected {req.type_name!r} "
                "(exact type_name is required, not optional)"
            ),
        )
    if rec_want != req.method_name:
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.MALFORMED,
            detail=(
                f"record want_method {rec_want!r} != expected {req.method_name!r} "
                "(exact want_method is required, not optional)"
            ),
        )

    # The metadata must state that the method was found.
    status = record.get("status")
    overloads = record.get("overloads")
    if status != "found":
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.NOT_FOUND,
            detail=f"record status is {status!r} (required to be exactly 'found')",
        )
    if not isinstance(overloads, (list, tuple)) or len(overloads) == 0:
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.NOT_FOUND,
            detail="no overloads present",
        )

    # One malformed entry taints the whole list.
    for ov in overloads:
        if not _well_formed_overload(ov):
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.MALFORMED,
                detail="an overload entry is malformed (not a mapping with str name/declaring_type)",
            )

    # A declared overload_count must match the list; a mismatch means it was truncated or padded.
    declared_overload_count = record.get("overload_count")
    if declared_overload_count is not None:
        if not _is_strict_int(declared_overload_count):
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.MALFORMED,
                detail="overload_count is not an integer",
            )
        if declared_overload_count != len(overloads):
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.TRUNCATED,
                detail=(
                    f"overload_count {declared_overload_count} disagrees with "
                    f"{len(overloads)} listed overloads"
                ),
            )

    # An incomplete candidate already matches name, declaring type, static flag and return type, but its params
    # are unknown or incomplete, so it could still be the target.
    matches: list[Mapping[str, Any]] = []
    incomplete_count = 0
    incomplete_reason: Optional[str] = None
    for ov in overloads:
        matched, reason = _overload_matches(ov, req)
        if matched:
            matches.append(ov)
        elif reason is not None:
            incomplete_count += 1
            if incomplete_reason is None:
                incomplete_reason = reason

    if len(matches) > 1:
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.AMBIGUOUS,
            detail=f"{len(matches)} overloads match the required signature",
        )

    if len(matches) == 1:
        # An incomplete target-shaped overload might resolve to the same signature, so uniqueness is unproven:
        # refuse rather than return MATCH.
        if incomplete_count:
            return SignatureFinding(
                key=req.key,
                label=req.label,
                status=SignatureStatus.AMBIGUOUS,
                detail=(
                    "one complete match coexists with "
                    f"{incomplete_count} incomplete target-shaped overload(s); "
                    "uniqueness is unresolved (first: "
                    f"{incomplete_reason})"
                ),
            )
        ov = matches[0]
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.MATCH,
            detail="complete, unambiguous declared-signature match",
            matched_declaring_type=str(ov.get("declaring_type")),
            matched_param_types=req.param_types,
            matched_return_type=str(ov.get("return_type")),
            matched_is_static=bool(ov.get("is_static")),
        )

    # An incomplete candidate is a more specific reason than "no matching overload".
    if incomplete_reason is not None:
        return SignatureFinding(
            key=req.key,
            label=req.label,
            status=SignatureStatus.INCOMPLETE,
            detail=incomplete_reason,
        )

    return SignatureFinding(
        key=req.key,
        label=req.label,
        status=SignatureStatus.NO_MATCHING_OVERLOAD,
        detail="no overload matches the required declared signature",
    )


def validate_reward_metadata(blob: Any) -> RewardContractEvidence:
    """Validate a declared-metadata blob (one record per key in :data:`REQUIRED_SIGNATURES`).

    Returns evidence whose ``authorizes`` is always ``False``. Raises :class:`RewardContractError` only if
    ``blob`` is not a mapping; a bad record yields a rejected finding.
    """
    if not isinstance(blob, Mapping):
        raise RewardContractError("metadata blob must be a mapping")

    findings: list[SignatureFinding] = []
    for req in REQUIRED_SIGNATURES:
        record = blob.get(req.key)
        findings.append(validate_signature_record(record, req))

    match_ok = all(f.ok for f in findings)

    return RewardContractEvidence(
        contract_version=CONTRACT_VERSION,
        match_ok=match_ok,
        findings=tuple(findings),
        candidate_ap_item_id=CANDIDATE_AP_ITEM_ID,
        candidate_inventory_resource_id=CANDIDATE_INVENTORY_RESOURCE_ID,
        candidate_quantity=CANDIDATE_QUANTITY,
        authorizes=False,  # invariant: no path sets this True
        non_authorizing_notes=_NON_AUTHORIZING_NOTES,
    )
