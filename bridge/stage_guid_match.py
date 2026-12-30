"""Pure matcher for exact stage-GUID collectible acquisition transitions.

Given two validated observer snapshots and a caller-supplied set of ``StageItemKey`` candidates, it returns the
candidates whose ``got`` flag went False -> True across one adjacent, same-boot step. No I/O and no state.
Malformed candidates raise ``ValueError``; an untrustworthy observation (wrong boot, sequence gap, unknown,
truncated or incomplete collectibles, duplicate identity) yields an empty result. Gameplay gating is the caller's.
"""

from __future__ import annotations

import dataclasses
from typing import Iterable, Optional

from .ipc import Collectible, ObserverSnapshot
from .snapshot_checks import is_strict_int

__all__ = [
    "StageItemKey",
    "UINT32_MAX",
    "ZERO_GUID",
    "collectibles_incomplete",
    "is_trustworthy_adjacent",
    "match_transitions",
    "observed_got_map",
]

# Collectible stage_id / item_id are System.UInt32 game values.
UINT32_MAX = 0xFFFFFFFF

# The all-zero GUID is the quarantine sentinel; a key built from it is rejected.
ZERO_GUID = "00000000-0000-0000-0000-000000000000"

# Canonical lowercase 8-4-4-4-12 GUID shape, as Collectible.guid reports it; checked by hand, no regex.
_GUID_GROUP_LENGTHS = (8, 4, 4, 4, 12)
_HEX_DIGITS = frozenset("0123456789abcdef")


def _is_canonical_nonzero_guid(value: object) -> bool:
    """True iff ``value`` is a canonical lowercase 8-4-4-4-12 hex GUID != zero."""
    if not isinstance(value, str):
        return False
    groups = value.split("-")
    if len(groups) != len(_GUID_GROUP_LENGTHS):
        return False
    for group, expected_len in zip(groups, _GUID_GROUP_LENGTHS):
        if len(group) != expected_len:
            return False
        for ch in group:
            if ch not in _HEX_DIGITS:
                return False
    return value != ZERO_GUID


def _is_uint32(value: object) -> bool:
    """True iff ``value`` is a plain int in [0, 0xFFFFFFFF] (bool rejected)."""
    # bool is an int subclass; a True/False id is a type confusion, not a value.
    if not is_strict_int(value):
        return False
    return 0 <= value <= UINT32_MAX


@dataclasses.dataclass(frozen=True)
class StageItemKey:
    """A hashable collectible identity ``(guid, stage_id, item_id)``.

    Raises ``ValueError`` unless ``guid`` is a canonical lowercase 8-4-4-4-12 non-zero GUID and
    ``stage_id`` / ``item_id`` are plain ints in the uint32 range (``bool`` is rejected).
    """

    guid: str
    stage_id: int
    item_id: int

    def __post_init__(self) -> None:
        if not _is_canonical_nonzero_guid(self.guid):
            raise ValueError(
                f"StageItemKey.guid must be a canonical nonzero lowercase "
                f"8-4-4-4-12 GUID, got {self.guid!r}"
            )
        if not _is_uint32(self.stage_id):
            raise ValueError(
                f"StageItemKey.stage_id must be a uint32 int (bool rejected), "
                f"got {self.stage_id!r}"
            )
        if not _is_uint32(self.item_id):
            raise ValueError(
                f"StageItemKey.item_id must be a uint32 int (bool rejected), "
                f"got {self.item_id!r}"
            )


def _validate_candidate_keys(candidate_keys: Iterable[StageItemKey]) -> frozenset[StageItemKey]:
    """Return the candidate keys as a frozenset.

    Raises ``ValueError`` on a non-``StageItemKey`` element or a duplicate: a config that lists the same
    identity twice is ambiguous.
    """
    seen: set[StageItemKey] = set()
    for key in candidate_keys:
        if not isinstance(key, StageItemKey):
            raise ValueError(
                f"candidate_keys must contain StageItemKey instances, got "
                f"{type(key).__name__}"
            )
        if key in seen:
            raise ValueError(f"duplicate candidate key: {key!r}")
        seen.add(key)
    return frozenset(seen)


def _trustworthy_adjacent(
    previous: Optional[ObserverSnapshot], current: ObserverSnapshot
) -> bool:
    """True iff ``previous`` and ``current`` form an adjacent, same-boot step with a complete collectibles section.

    Returns ``False`` rather than raising: an unusable observation is a normal runtime condition.
    """
    if previous is None:
        return False

    # No cross-boot step.
    if not isinstance(previous.boot_id, str) or not previous.boot_id:
        return False
    if not isinstance(current.boot_id, str) or not current.boot_id:
        return False
    if previous.boot_id != current.boot_id:
        return False

    # Sequences must be non-negative ints (bool rejected) and adjacent: a gap or regression is untrusted.
    prev_seq = previous.sequence
    cur_seq = current.sequence
    if isinstance(prev_seq, bool) or isinstance(cur_seq, bool):
        return False
    if not isinstance(prev_seq, int) or not isinstance(cur_seq, int):
        return False
    if prev_seq < 0 or cur_seq < 0:
        return False
    if cur_seq != prev_seq + 1:
        return False

    if not (previous.collectibles_known and current.collectibles_known):
        return False
    if previous.collectibles_truncated or current.collectibles_truncated:
        return False

    # ObserverSnapshot has no typed ``incomplete`` field; read it from the raw blob.
    if _collectibles_incomplete(previous) or _collectibles_incomplete(current):
        return False

    return True


def _collectibles_incomplete(snapshot: ObserverSnapshot) -> bool:
    """True iff the raw snapshot has ``collectibles.incomplete == true``.

    The field is optional; only a literal ``True`` counts.
    """
    raw = getattr(snapshot, "raw", None)
    if not isinstance(raw, dict):
        return False
    collectibles = raw.get("collectibles")
    if not isinstance(collectibles, dict):
        return False
    return collectibles.get("incomplete") is True


def _observed_got_map(
    snapshot: ObserverSnapshot,
) -> Optional[dict[StageItemKey, bool]]:
    """Build ``{StageItemKey: got_bool}`` from one snapshot's collectibles.

    Rows with an unusable identity are skipped. Rows with a valid identity but a non-bool ``got`` add no
    value. Returns ``None`` when the same valid identity appears on more than one row, whatever its ``got``.
    """
    out: dict[StageItemKey, bool] = {}
    # Tracks every valid identity regardless of got, so a repeat is caught even when one row has an unknown got.
    seen: set[StageItemKey] = set()
    collectible: Collectible
    for collectible in snapshot.collectibles:
        if not _is_canonical_nonzero_guid(collectible.guid):
            continue
        if not _is_uint32(collectible.stage_id) or not _is_uint32(collectible.item_id):
            continue
        key = StageItemKey(
            guid=collectible.guid,
            stage_id=collectible.stage_id,
            item_id=collectible.item_id,
        )
        if key in seen:
            return None
        seen.add(key)
        got = collectible.got
        if isinstance(got, bool):
            out[key] = got
    return out


# Public wrappers so other modules (e.g. bridge.stage_item_detector) need not import the private helpers.
def is_trustworthy_adjacent(
    previous: Optional[ObserverSnapshot], current: ObserverSnapshot
) -> bool:
    """Public alias of :func:`_trustworthy_adjacent`."""
    return _trustworthy_adjacent(previous, current)


def collectibles_incomplete(snapshot: ObserverSnapshot) -> bool:
    """Public alias of :func:`_collectibles_incomplete`."""
    return _collectibles_incomplete(snapshot)


def observed_got_map(
    snapshot: ObserverSnapshot,
) -> Optional[dict[StageItemKey, bool]]:
    """Public alias of :func:`_observed_got_map`."""
    return _observed_got_map(snapshot)


def match_transitions(
    previous: Optional[ObserverSnapshot],
    current: ObserverSnapshot,
    candidate_keys: Iterable[StageItemKey],
) -> tuple[StageItemKey, ...]:
    """Return the candidate keys that went exactly ``False -> True`` this step.

    A ``None`` ``previous`` (no baseline) yields an empty result, as does an untrustworthy observation. The
    result is sorted by ``(guid, stage_id, item_id)``; there is no dedup across calls.

    Raises ``ValueError`` if ``candidate_keys`` contains a non-``StageItemKey`` or a duplicate.
    """
    # Malformed candidates raise; an untrustworthy observation returns an empty result.
    candidates = _validate_candidate_keys(candidate_keys)
    if not candidates:
        return ()

    if previous is None or current is None or not _trustworthy_adjacent(previous, current):
        return ()

    prev_map = _observed_got_map(previous)
    cur_map = _observed_got_map(current)
    if prev_map is None or cur_map is None:
        return ()

    matched: list[StageItemKey] = []
    for key in candidates:
        prev_got = prev_map.get(key)
        cur_got = cur_map.get(key)
        if prev_got is None or cur_got is None:
            # Absent on a side (the maps hold only real bools): no baseline, no match.
            continue
        if prev_got is False and cur_got is True:
            matched.append(key)

    # Sorted for a stable order; ``candidates`` is a set.
    matched.sort(key=lambda k: (k.guid, k.stage_id, k.item_id))
    return tuple(matched)
