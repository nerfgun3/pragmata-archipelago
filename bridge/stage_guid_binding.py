"""Binding from exact stage-GUID keys to AP location ids, with a scope-local event identity.

Given two observer snapshots and ``StageItemKey -> ap_location_id`` bindings, :func:`propose_stage_guid_checks`
returns the bindings whose key flipped False -> True (all flip and trust logic is in
:func:`bridge.stage_guid_match.match_transitions`). The event identity holds the scope and the key but not the AP
id, boot or sequence: rebinding an identity to another AP id trips the journal's conflict check. Pure; the scope
and AP ids are caller assertions.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Iterable, Mapping, Optional

from .ipc import ObserverSnapshot
from .stage_guid_match import StageItemKey, match_transitions
from .snapshot_checks import is_strict_int

__all__ = [
    "AP_LOCATION_ID_MIN",
    "AP_LOCATION_ID_MAX",
    "EXPERIMENT_SCOPE_MAX_LEN",
    "EVENT_DOMAIN_TAG",
    "StageGuidCheckBinding",
    "StageGuidProposal",
    "event_key_for",
    "propose_stage_guid_checks",
]

# The journal requires ``location_id > 0``; the upper bound is the JSON-safe ceiling (2**53-1), so an id also
# survives a JS number round trip on the AP wire. A shape check only.
AP_LOCATION_ID_MIN = 1
AP_LOCATION_ID_MAX = 2**53 - 1

# A longer ``experiment_scope`` is rejected, not truncated.
EXPERIMENT_SCOPE_MAX_LEN = 256

# Keeps this event_key out of other subsystems' namespaces.
EVENT_DOMAIN_TAG = "pragmata.stage_guid_check/1"


def _is_valid_ap_location_id(value: object) -> bool:
    """True iff ``value`` is a positive JSON-safe AP id int (<= 2**53-1); ``bool`` is rejected."""
    if not is_strict_int(value):
        return False
    return AP_LOCATION_ID_MIN <= value <= AP_LOCATION_ID_MAX


def _validate_experiment_scope(experiment_scope: object) -> str:
    """Return the scope unchanged if it is a non-blank, bounded string, else raise."""
    if not isinstance(experiment_scope, str):
        raise ValueError(
            f"experiment_scope must be a str, got {type(experiment_scope).__name__}"
        )
    if not experiment_scope.strip():
        raise ValueError("experiment_scope must be a nonblank string")
    if len(experiment_scope) > EXPERIMENT_SCOPE_MAX_LEN:
        raise ValueError(
            f"experiment_scope must be at most {EXPERIMENT_SCOPE_MAX_LEN} "
            f"characters, got {len(experiment_scope)}"
        )
    return experiment_scope


def event_key_for(experiment_scope: str, key: StageItemKey) -> str:
    """Deterministic, domain-tagged JSON event identity for one scope and key.

    Holds the domain tag, the scope and the key triple only; ``sort_keys`` keeps it byte-stable, which the
    journal relies on to recognise a repeat. Raises ``ValueError`` on a bad scope or a non-``StageItemKey``.
    """
    scope = _validate_experiment_scope(experiment_scope)
    if not isinstance(key, StageItemKey):
        raise ValueError(
            f"key must be a StageItemKey, got {type(key).__name__}"
        )
    return json.dumps(
        {
            "domain": EVENT_DOMAIN_TAG,
            "scope": scope,
            "guid": key.guid,
            "stage_id": key.stage_id,
            "item_id": key.item_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


@dataclasses.dataclass(frozen=True)
class StageGuidCheckBinding:
    """An explicit ``StageItemKey -> ap_location_id`` binding (caller-asserted).

    Raises ``ValueError`` unless ``key`` is a :class:`StageItemKey` and ``ap_location_id`` is a plain int in
    [1, 2**53-1] (``bool`` rejected).
    """

    key: StageItemKey
    ap_location_id: int

    def __post_init__(self) -> None:
        if not isinstance(self.key, StageItemKey):
            raise ValueError(
                f"StageGuidCheckBinding.key must be a StageItemKey, got "
                f"{type(self.key).__name__}"
            )
        if not _is_valid_ap_location_id(self.ap_location_id):
            raise ValueError(
                f"StageGuidCheckBinding.ap_location_id must be a positive int in "
                f"[{AP_LOCATION_ID_MIN}, {AP_LOCATION_ID_MAX}] (bool rejected), "
                f"got {self.ap_location_id!r}"
            )


@dataclasses.dataclass(frozen=True)
class StageGuidProposal:
    """One matched acquisition: its ``event_key`` (see :func:`event_key_for`), AP location id and flipped key."""

    event_key: str
    ap_location_id: int
    key: StageItemKey


def _validate_bindings(
    bindings: Iterable[StageGuidCheckBinding],
) -> list[StageGuidCheckBinding]:
    """Validate the binding set as one-to-one; duplicate keys or AP ids raise ``ValueError``.

    Checked before any dict is built, so a mapping never silently collapses a conflict.
    """
    materialised = list(bindings)
    seen_keys: set[StageItemKey] = set()
    seen_ap_ids: set[int] = set()
    for binding in materialised:
        if not isinstance(binding, StageGuidCheckBinding):
            raise ValueError(
                f"bindings must contain StageGuidCheckBinding instances, got "
                f"{type(binding).__name__}"
            )
        if binding.key in seen_keys:
            raise ValueError(f"duplicate binding key: {binding.key!r}")
        if binding.ap_location_id in seen_ap_ids:
            raise ValueError(
                f"duplicate binding ap_location_id: {binding.ap_location_id!r}"
            )
        seen_keys.add(binding.key)
        seen_ap_ids.add(binding.ap_location_id)
    return materialised


def propose_stage_guid_checks(
    previous: Optional[ObserverSnapshot],
    current: ObserverSnapshot,
    bindings: Iterable[StageGuidCheckBinding],
    *,
    experiment_scope: str,
) -> tuple[StageGuidProposal, ...]:
    """Return one proposal per binding whose key flipped False -> True this step.

    ``previous`` may be ``None`` (no baseline, no proposals). Output follows the matcher's sorted order and is
    empty for an untrustworthy observation. Pure, with no dedup: repeated calls return equal proposals.

    Raises ``ValueError`` on a blank, over-long or non-string scope, a non-binding element, or a duplicate
    binding key or AP id.
    """
    scope = _validate_experiment_scope(experiment_scope)
    validated = _validate_bindings(bindings)

    ap_id_by_key: Mapping[StageItemKey, int] = {
        binding.key: binding.ap_location_id for binding in validated
    }

    matched = match_transitions(previous, current, ap_id_by_key.keys())

    return tuple(
        StageGuidProposal(
            event_key=event_key_for(scope, key),
            ap_location_id=ap_id_by_key[key],
            key=key,
        )
        for key in matched
    )
