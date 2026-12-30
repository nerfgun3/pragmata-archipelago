"""State-unit bit detector: a pure decision core plus a thin Journal adapter.

Reads the observer's ``state_units`` block (``app.StateManager`` unit ``StateBits``). A bound hash whose mask bit
is newly set is AUTO_SENT (a pending AP check in the Journal) or PARKED (sticky, released only by an operator).
AUTO_SEND needs a mode-qualified pair with fresh, known blocks, no discontinuity (units added or removed, bits
to or from null, a mask bit cleared, a ``version`` change), at most ``max_auto_per_step`` changed units (more
for log-only or stamp steps), and an observed clear -> set. A binding key is a unit hash or, for a second mask on
one unit, ``(mask << 32) | hash``. Unbound flips are only counted. Nothing here sends to AP or touches the game.
"""

from __future__ import annotations

import dataclasses
import json
import os
from typing import AbstractSet, Any, Mapping, Optional

from .ipc import ObserverSnapshot
from .journal import AcceptedEventConflict
from .snapshot_checks import is_mode_qualified_pair, is_strict_int, reject_duplicate_keys
from .state_units import (ALLOWED_MASKS, ANY_MASK, EXTRA_MASKS, KEY_SHIFT, UINT32_MAX, StateUnitsBlock,
                          block_from_snapshot, unit_of)

__all__ = [
    "AUTO_SEND", "PARK", "AUTO_REASON", "PARK_REASONS", "PARK_KIND", "UNBOUND_FLIP_KIND",
    "EVENT_DOMAIN_TAG", "BASELINE_SCHEMA", "SKIPPED_UNTRUSTED_CURRENT",
    "SKIPPED_STALE_BLOCK", "SKIPPED_WATCH_LIST_MISMATCH",
    "Decision", "StepResult", "NotParkedError", "ParkedLocationMismatch", "BaselineError",
    "validate_masks", "validate_bindings", "event_key_for", "decide_step",
    "known_sets", "apply_step", "release_parked", "quarantine_unbound_flips",
    "capture_baseline", "write_baseline", "load_baseline",
]

AUTO_SEND = "AUTO_SEND"
PARK = "PARK"
AUTO_REASON = "auto"

REASON_NOT_MODE_QUALIFIED = "not_mode_qualified"
REASON_STATE_DISCONTINUITY = "state_discontinuity"
REASON_BULK_CHANGE = "bulk_change"
LOG_BIT = 0x01  # Data-log / archive_entry unit bit.
REASON_NO_OBSERVED_TRANSITION = "no_observed_transition"
PARK_REASONS = (
    REASON_NOT_MODE_QUALIFIED,
    REASON_STATE_DISCONTINUITY,
    REASON_BULK_CHANGE,
    REASON_NO_OBSERVED_TRANSITION,
)
SKIPPED_UNTRUSTED_CURRENT = "untrusted_current"
SKIPPED_STALE_BLOCK = "stale_block"
SKIPPED_WATCH_LIST_MISMATCH = "watch_list_mismatch"

EVENT_DOMAIN_TAG = "pragmata.state_unit_check/1"
PARK_KIND = "pragmata.state_unit_parked/1"
UNBOUND_FLIP_KIND = "pragmata.state_unit_unbound_flip/1"
BASELINE_SCHEMA = "pragmata.state_unit_baseline/1"

SCOPE_MAX_LEN = 256
AP_ID_MAX = 2**53 - 1
MAX_BASELINE_BYTES = 1 * 1024 * 1024
MAX_BASELINE_KEYS = 4096
MAX_BOOT_ID_LEN = 256
MAX_OPERATOR_NOTE_LEN = 1024


class NotParkedError(ValueError):
    """release_parked was asked to release a hash that is not currently parked."""


class ParkedLocationMismatch(ValueError):
    """The current binding's AP location id differs from the park record's."""


class BaselineError(ValueError):
    """A baseline could not be captured, or a baseline record/file is invalid."""


@dataclasses.dataclass(frozen=True)
class Decision:
    hash: int
    ap_location_id: int
    action: str
    reason: str


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]
    decisions: tuple[Decision, ...]
    mode_qualified: bool
    units_trusted: bool          # previous block present, valid and known
    qualified: bool              # mode_qualified and units_trusted
    discontinuity: bool = False
    bulk: bool = False
    version_changed: bool = False
    changed_unit_count: int = 0  # Watched units whose bits changed (bound or not).
    flip_count: int = 0          # Mask clear -> set (bound or not).
    cleared_count: int = 0       # Mask set -> clear.
    units_added: int = 0
    units_removed: int = 0
    unbound_flips: tuple[int, ...] = ()  # Mask clear -> set of unbound hashes (never sent).

    @property
    def unbound_flip_count(self) -> int:
        return len(self.unbound_flips)

    @property
    def auto_sends(self) -> tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.action == AUTO_SEND)

    @property
    def parks(self) -> tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.action == PARK)


def _is_u32(value: object) -> bool:
    return is_strict_int(value) and 0 <= value <= UINT32_MAX  # type: ignore[operator]


def _is_key(value: object) -> bool:
    """A uint32 unit hash, or an extra binding key ``(mask << 32) | hash`` with a single-bit extra mask."""
    return (_is_u32(value)
            or (is_strict_int(value) and (value >> KEY_SHIFT) in EXTRA_MASKS))  # type: ignore[operator]


def validate_masks(masks: Mapping[int, int]) -> dict[int, int]:
    """``key -> mask``: uint32 hashes with masks in :data:`ALLOWED_MASKS`; an extra binding key carries its own."""
    if not isinstance(masks, Mapping):
        raise ValueError("masks must be a Mapping[int, int]")
    out: dict[int, int] = {}
    for h, mask in masks.items():
        if not _is_key(h):
            raise ValueError(f"mask hash must be a uint32 or an extra binding key: {h!r}")
        if not is_strict_int(mask) or mask not in ALLOWED_MASKS:
            raise ValueError(f"mask for {h} must be one of {sorted(ALLOWED_MASKS)}")
        if not _is_u32(h) and mask != h >> KEY_SHIFT:
            raise ValueError(f"extra binding key {h} does not encode its mask")
        out[h] = mask
    return out


def validate_bindings(bindings: Mapping[int, int], masks: Mapping[int, int]) -> dict[int, int]:
    """One-to-one ``hash -> AP location id``; every bound hash needs a mask.

    A hash with the any-bit mask (:data:`ANY_MASK`, story abilities) cannot be bound."""
    if not isinstance(bindings, Mapping):
        raise ValueError("bindings must be a Mapping[int, int]")
    m = validate_masks(masks)
    out: dict[int, int] = {}
    seen: set[int] = set()
    for h, ap_id in bindings.items():
        if not _is_key(h) or h not in m:
            raise ValueError(f"bound hash must be a uint32 / binding key with a mask: {h!r}")
        if m[h] == ANY_MASK:
            raise ValueError(f"ability (any-bit) hash {h} cannot be bound")
        if not is_strict_int(ap_id) or not 1 <= ap_id <= AP_ID_MAX:
            raise ValueError(f"ap_location_id must be a positive JSON-safe int: {ap_id!r}")
        if ap_id in seen:
            raise ValueError(f"duplicate binding ap_location_id: {ap_id!r}")
        seen.add(ap_id)
        out[h] = ap_id
    return out


def _check_scope(scope: object, exc: type = ValueError) -> str:
    if not isinstance(scope, str) or not scope.strip() or len(scope) > SCOPE_MAX_LEN:
        raise exc("scope must be a nonblank bounded string")
    return scope


def event_key_for(scope: str, unit_hash: int) -> str:
    """Deterministic domain-tagged event identity (scope + hash; an extra binding key adds its mask)."""
    _check_scope(scope)
    if not _is_key(unit_hash):
        raise ValueError("unit hash must be a uint32 or an extra binding key")
    ident = {"domain": EVENT_DOMAIN_TAG, "scope": scope, "hash": unit_of(unit_hash)}
    if not _is_u32(unit_hash):
        ident["mask"] = unit_hash >> KEY_SHIFT
    return json.dumps(ident, sort_keys=True, separators=(",", ":"))


def _hash_set(value: AbstractSet[int], name: str) -> frozenset[int]:
    if not isinstance(value, AbstractSet) or not all(_is_key(h) for h in value):
        raise ValueError(f"{name} must be a set of uint32 hashes / binding keys")
    return frozenset(value)


def _trusted(block: Optional[StateUnitsBlock]) -> bool:
    return block is not None and block.known


def _is_set(bits: Optional[int], mask: int) -> bool:
    return bits is not None and (bits & mask) != 0


@dataclasses.dataclass(frozen=True)
class _Diff:
    discontinuity: bool = False
    bulk: bool = False
    version_changed: bool = False
    changed: int = 0
    flips: frozenset[int] = frozenset()
    cleared: int = 0
    added: int = 0
    removed: int = 0


def _fresh(block: Optional[StateUnitsBlock], snapshot: Optional[ObserverSnapshot]) -> bool:
    """A parsed block is fresh iff it was read in its own snapshot's poll."""
    return block is None or (snapshot is not None and block.read_sequence == snapshot.sequence)


def _covers(block: Optional[StateUnitsBlock], bound: Mapping[int, int]) -> bool:
    """A parsed block lists every bound hash (absent block: nothing to compare)."""
    if block is None:
        return True
    have = block.bits_map()
    return all(unit_of(h) in have for h in bound)


def _diff(prev: StateUnitsBlock, cur: StateUnitsBlock, masks: Mapping[int, int],
          max_auto: int, park_on_version_change: bool, max_log: int = 0,
          stamp_units: AbstractSet[int] = frozenset()) -> _Diff:
    p, c = prev.bits_map(), cur.bits_map()
    added = len(set(c) - set(p))
    removed = len(set(p) - set(c))
    discontinuity = bool(added or removed)
    changed = cleared = log_only = stamp_n = 0
    flips: set[int] = set()
    moved: set[int] = set()
    for h in set(p) & set(c):
        pb, cb = p[h], c[h]
        if pb == cb:
            continue
        if (h in stamp_units and pb is not None and cb is not None
                and (pb & cb) == pb):
            stamp_n += 1  # a pure bit set, counted against max_log below
            moved.add(h)
            continue
        changed += 1
        if pb is None or cb is None:
            discontinuity = True
            continue
        moved.add(h)
        if not pb & LOG_BIT and cb & LOG_BIT and not pb & ~cb:
            # Log unit: bit 0 set and no bit dropped; a first read may set companion bits too (0 -> 33).
            log_only += 1
    for h, mask in masks.items():  # per binding key: a unit may carry several single-bit keys
        u = unit_of(h)
        if u not in moved:
            continue
        pb, cb = p[u], c[u]
        if pb & mask and not cb & mask:
            cleared += 1
            discontinuity = True
        elif not pb & mask and cb & mask:
            flips.add(h)
        elif mask == ANY_MASK and cb:
            flips.add(h)  # ability unit: any change to a nonzero value
    version_changed = prev.version != cur.version
    # A step whose changed units are all log-only gets the higher max_log cap. Stamp units that only gained
    # bits (a bingo-completing purchase flips several at once) have their own max_log cap and are not counted
    # in ``changed``.
    bulk = (changed > (max(max_auto, max_log) if log_only == changed else max_auto)
            or stamp_n > max_log)
    if version_changed and (park_on_version_change or bulk):
        discontinuity = True
    return _Diff(discontinuity, bulk, version_changed, changed, frozenset(flips),
                 cleared, added, removed)


def decide_step(
    previous: Optional[ObserverSnapshot],
    current: ObserverSnapshot,
    *,
    masks: Mapping[int, int],
    bindings: Mapping[int, int],
    baseline: AbstractSet[int],
    accepted: AbstractSet[int],
    parked: AbstractSet[int],
    max_auto_per_step: int = 2,
    park_on_version_change: bool = True,
    max_log_per_step: int = 6,
    stamp_units: AbstractSet[int] = frozenset(),
) -> StepResult:
    """Decide AUTO_SEND / PARK for every newly set bound hash this step (pure).

    ``park_on_version_change`` (default True) treats any Units-list ``version`` change as a discontinuity.
    """
    m = validate_masks(masks)
    bound = validate_bindings(bindings, m)
    baseline_s = _hash_set(baseline, "baseline")
    accepted_s = _hash_set(accepted, "accepted")
    parked_s = _hash_set(parked, "parked")
    if not is_strict_int(max_auto_per_step) or max_auto_per_step < 0:
        raise ValueError("max_auto_per_step must be a non-negative int")
    if not is_strict_int(max_log_per_step) or max_log_per_step < 0:
        raise ValueError("max_log_per_step must be a non-negative int")
    if not isinstance(park_on_version_change, bool):
        raise ValueError("park_on_version_change must be a bool")
    if not isinstance(current, ObserverSnapshot):
        raise ValueError("current must be an ObserverSnapshot")
    if previous is not None and not isinstance(previous, ObserverSnapshot):
        raise ValueError("previous must be an ObserverSnapshot or None")

    stamp_units_s = _hash_set(stamp_units, "stamp_units")
    cur = block_from_snapshot(current)
    if not _trusted(cur):
        return StepResult(SKIPPED_UNTRUSTED_CURRENT, (), False, False, False)
    assert cur is not None
    prev = block_from_snapshot(previous)
    if not (_fresh(cur, current) and _fresh(prev, previous)):
        return StepResult(SKIPPED_STALE_BLOCK, (), False, False, False)
    if not (_covers(cur, bound) and _covers(prev, bound)):
        return StepResult(SKIPPED_WATCH_LIST_MISMATCH, (), False, False, False)
    units_trusted = _trusted(prev)
    mode_ok = is_mode_qualified_pair(previous, current)
    qualified = mode_ok and units_trusted
    diff = (_diff(prev, cur, m, max_auto_per_step, park_on_version_change,
                  max_log_per_step, stamp_units_s)
            if qualified and prev is not None else _Diff())

    cur_bits = cur.bits_map()
    decisions: list[Decision] = []
    for h in sorted(bound):
        if not _is_set(cur_bits.get(unit_of(h)), m[h]):
            continue
        if h in baseline_s or h in accepted_s or h in parked_s:
            continue
        if not qualified:
            reason = REASON_NOT_MODE_QUALIFIED
        elif diff.discontinuity:
            reason = REASON_STATE_DISCONTINUITY
        elif diff.bulk:
            reason = REASON_BULK_CHANGE
        elif h not in diff.flips:
            reason = REASON_NO_OBSERVED_TRANSITION
        else:
            reason = AUTO_REASON
        decisions.append(Decision(h, bound[h], AUTO_SEND if reason == AUTO_REASON else PARK, reason))

    return StepResult(
        skipped=None, decisions=tuple(decisions), mode_qualified=mode_ok,
        units_trusted=units_trusted, qualified=qualified, discontinuity=diff.discontinuity,
        bulk=diff.bulk, version_changed=diff.version_changed, changed_unit_count=diff.changed,
        flip_count=len(diff.flips), cleared_count=diff.cleared, units_added=diff.added,
        units_removed=diff.removed,
        unbound_flips=tuple(sorted(h for h in diff.flips if h not in bound)),
    )


# Journal adapter (existing public Journal API only).
def _compact(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _park_index(journal: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in journal.quarantine_entries():
        if entry.get("kind") != PARK_KIND:
            continue
        try:
            data = json.loads(entry.get("detail"))
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        scope, event_key, ap_id = data.get("scope"), data.get("event_key"), data.get("ap_location_id")
        if not isinstance(scope, str) or not isinstance(event_key, str):
            continue
        out.append({"id": int(entry["id"]), "scope": scope, "event_key": event_key,
                    "ap_location_id": ap_id if is_strict_int(ap_id) else None})
    return out


def _scope_parks(index: list[dict[str, Any]], scope: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for park in index:
        if park["scope"] == scope:
            out.setdefault(park["event_key"], []).append(park)
    return out


def _known(journal: Any, scope: str, bound: Mapping[int, int],
           parks: Mapping[str, Any]) -> tuple[frozenset[int], frozenset[int]]:
    accepted: set[int] = set()
    parked: set[int] = set()
    for h in bound:
        key = event_key_for(scope, h)
        if journal.is_event_accepted(key):
            accepted.add(h)
        elif key in parks:
            parked.add(h)
    return frozenset(accepted), frozenset(parked)


def known_sets(journal: Any, scope: str, bindings: Mapping[int, int],
               masks: Mapping[int, int]) -> tuple[frozenset[int], frozenset[int]]:
    """``(accepted, parked)`` hash sets for ``scope`` (a released hash is accepted)."""
    bound = validate_bindings(bindings, masks)
    return _known(journal, scope, bound, _scope_parks(_park_index(journal), scope))


def _check_boot_seq(boot_id: object, sequence: object) -> None:
    if not isinstance(boot_id, str) or not boot_id or len(boot_id) > MAX_BOOT_ID_LEN:
        raise ValueError("boot_id must be a nonempty bounded string")
    if not is_strict_int(sequence) or sequence < 1:  # type: ignore[operator]
        raise ValueError("sequence must be an int >= 1")


def apply_step(journal: Any, scope: str, step: StepResult, bindings: Mapping[int, int],
               masks: Mapping[int, int], *, boot_id: str, sequence: int) -> dict[str, int]:
    """Persist one StepResult (idempotent); the whole batch is validated first.

    Any inconsistent decision raises ``ValueError`` (nothing written); an AUTO hash already accepted for a
    different location raises :class:`AcceptedEventConflict`. A hash parked in this scope, or whose AP
    location is held by an unreleased park in any scope, is never accepted here.
    """
    if not isinstance(step, StepResult):
        raise ValueError("step must be a StepResult")
    bound = validate_bindings(bindings, masks)
    _check_scope(scope)
    _check_boot_seq(boot_id, sequence)
    counts = {"auto_new": 0, "auto_repeat": 0, "auto_blocked_parked": 0,
              "park_new": 0, "park_existing": 0, "park_skipped_accepted": 0}
    if step.skipped is not None or not step.decisions:
        return counts

    seen: set[int] = set()
    for d in step.decisions:
        if not isinstance(d, Decision):
            raise ValueError("step.decisions must contain only Decision instances")
        if d.hash not in bound or bound[d.hash] != d.ap_location_id:
            raise ValueError(f"decision does not match bindings: {d.hash!r}")
        if d.hash in seen:
            raise ValueError(f"duplicate decision for hash: {d.hash!r}")
        seen.add(d.hash)
        if d.action == AUTO_SEND:
            if (d.reason != AUTO_REASON or step.qualified is not True
                    or step.bulk or step.discontinuity):
                raise ValueError(f"inconsistent AUTO_SEND decision: {d.hash!r}")
        elif d.action == PARK:
            if d.reason not in PARK_REASONS:
                raise ValueError(f"unknown park reason {d.reason!r}")
        else:
            raise ValueError(f"unknown decision action {d.action!r}")

    index = _park_index(journal)
    accepted, parked = _known(journal, scope, bound, _scope_parks(index, scope))
    parked_locations = frozenset(
        p["ap_location_id"] for p in index
        if p["ap_location_id"] is not None and not journal.is_event_accepted(p["event_key"]))
    plan: list[tuple[str, str, Decision]] = []
    for d in step.decisions:
        key = event_key_for(scope, d.hash)
        if d.action == AUTO_SEND:
            if d.hash in accepted:
                existing = journal.accepted_event(key)
                if existing is None or existing.location_id != d.ap_location_id:
                    raise AcceptedEventConflict(
                        f"event already accepted for another location: {d.hash!r}")
                counts["auto_repeat"] += 1
            elif d.hash in parked or d.ap_location_id in parked_locations:
                counts["auto_blocked_parked"] += 1
            else:
                plan.append((AUTO_SEND, key, d))
        elif d.hash in accepted:
            counts["park_skipped_accepted"] += 1
        elif d.hash in parked:
            counts["park_existing"] += 1
        else:
            plan.append((PARK, key, d))

    m = validate_masks(masks)
    for action, key, d in plan:
        if action == AUTO_SEND:
            detail = _compact({"reason": AUTO_REASON, "boot_id": boot_id, "sequence": sequence})
            if journal.accept_event_and_mark_pending(key, d.ap_location_id, detail=detail):
                counts["auto_new"] += 1
            else:
                counts["auto_repeat"] += 1
        else:
            journal.quarantine(PARK_KIND, _compact({
                "schema": PARK_KIND, "scope": scope, "event_key": key, "hash": d.hash,
                "mask": m[d.hash], "ap_location_id": d.ap_location_id, "reason": d.reason,
                "boot_id": boot_id, "sequence": sequence,
            }))
            counts["park_new"] += 1
    return counts


def release_parked(journal: Any, scope: str, unit_hash: int, bindings: Mapping[int, int],
                   masks: Mapping[int, int], *, operator_note: str) -> bool:
    """Operator release of one currently parked hash into an accepted event."""
    bound = validate_bindings(bindings, masks)
    if not _is_key(unit_hash) or unit_hash not in bound:
        raise NotParkedError("hash is not bound")
    if (not isinstance(operator_note, str) or not operator_note.strip()
            or len(operator_note) > MAX_OPERATOR_NOTE_LEN):
        raise ValueError("operator_note must be a nonblank bounded string")
    key = event_key_for(scope, unit_hash)
    if journal.is_event_accepted(key):
        raise NotParkedError("hash is already accepted, not parked")
    parks = _scope_parks(_park_index(journal), scope).get(key)
    if not parks:
        raise NotParkedError("hash is not parked")
    if {p["ap_location_id"] for p in parks} != {bound[unit_hash]}:
        raise ParkedLocationMismatch("park record ap_location_id differs from the current binding")
    detail = _compact({"reason": "operator_release", "operator_note": operator_note,
                       "park_entry_ids": sorted(p["id"] for p in parks)})
    return journal.accept_event_and_mark_pending(key, bound[unit_hash], detail=detail)


def quarantine_unbound_flips(journal: Any, scope: str, step: StepResult,
                             bindings: Mapping[int, int], masks: Mapping[int, int], *,
                             boot_id: str, sequence: int) -> dict[str, int]:
    """Record each unbound flip in ``step`` for operator review (never sent, never releasable).

    One :data:`UNBOUND_FLIP_KIND` quarantine entry per (scope, hash, boot_id, sequence); re-applying a step
    writes nothing new. A bound or unwatched hash in ``unbound_flips`` raises ``ValueError``.
    """
    if not isinstance(step, StepResult):
        raise ValueError("step must be a StepResult")
    m = validate_masks(masks)
    bound = validate_bindings(bindings, m)
    _check_scope(scope)
    _check_boot_seq(boot_id, sequence)
    counts = {"unbound_new": 0, "unbound_existing": 0}
    if step.skipped is not None or not step.unbound_flips:
        return counts
    for h in step.unbound_flips:
        if not _is_key(h) or h not in m or h in bound:
            raise ValueError(f"unbound flip is not an unbound watched hash: {h!r}")
    seen: set[tuple[str, int, str, int]] = set()
    for entry in journal.quarantine_entries():
        if entry.get("kind") != UNBOUND_FLIP_KIND:
            continue
        try:
            data = json.loads(entry.get("detail"))
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            seen.add((data.get("scope"), data.get("hash"), data.get("boot_id"), data.get("sequence")))
    for h in step.unbound_flips:
        if (scope, h, boot_id, sequence) in seen:
            counts["unbound_existing"] += 1
            continue
        journal.quarantine(UNBOUND_FLIP_KIND, _compact({
            "schema": UNBOUND_FLIP_KIND, "scope": scope, "hash": h, "mask": m[h],
            "boot_id": boot_id, "sequence": sequence, "qualified": step.qualified,
            "bulk": step.bulk, "discontinuity": step.discontinuity,
        }))
        counts["unbound_new"] += 1
    return counts


# Bind baseline.
def capture_baseline(previous: Optional[ObserverSnapshot], current: ObserverSnapshot,
                     masks: Mapping[int, int], bindings: Mapping[int, int],
                     scope: str) -> dict[str, Any]:
    """Bound hashes whose mask is set in both blocks of a qualified bind pair.

    A hash that flips inside the bind pair stays out, so the next step parks it.
    """
    _check_scope(scope, BaselineError)
    m = validate_masks(masks)
    bound = validate_bindings(bindings, m)
    prev, cur = block_from_snapshot(previous), block_from_snapshot(current)
    if not (is_mode_qualified_pair(previous, current) and _trusted(prev) and _trusted(cur)):
        raise BaselineError("baseline requires a mode-qualified pair with known state_units")
    assert prev is not None and cur is not None
    if not (_fresh(prev, previous) and _fresh(cur, current)):
        raise BaselineError("baseline requires fresh state_units blocks (read_sequence == sequence)")
    if not (_covers(prev, bound) and _covers(cur, bound)):
        raise BaselineError("baseline blocks do not list every bound hash")
    p, c = prev.bits_map(), cur.bits_map()
    hashes = sorted(h for h in bound
                    if _is_set(p.get(unit_of(h)), m[h]) and _is_set(c.get(unit_of(h)), m[h]))
    record = {"schema": BASELINE_SCHEMA, "scope": scope, "boot_id": current.boot_id,
              "sequence": current.sequence, "set_hashes": hashes}
    _validate_baseline(record, scope=scope)
    return record


def _validate_baseline(record: object, *, scope: str) -> frozenset[int]:
    if not isinstance(record, dict) or set(record) != {
            "schema", "scope", "boot_id", "sequence", "set_hashes"}:
        raise BaselineError("baseline record fields invalid")
    if record["schema"] != BASELINE_SCHEMA:
        raise BaselineError("baseline schema mismatch")
    if record["scope"] != _check_scope(scope, BaselineError):
        raise BaselineError("baseline scope mismatch")
    try:
        _check_boot_seq(record["boot_id"], record["sequence"])
    except ValueError as exc:
        raise BaselineError(str(exc)) from None
    rows = record["set_hashes"]
    if not isinstance(rows, list) or len(rows) > MAX_BASELINE_KEYS:
        raise BaselineError("baseline set_hashes invalid or too many")
    if not all(_is_key(h) for h in rows) or rows != sorted(set(rows)):
        raise BaselineError("baseline set_hashes must be sorted unique uint32 / binding keys")
    return frozenset(rows)


def write_baseline(path: str, record: Mapping[str, Any]) -> None:
    """Write a validated baseline record with exclusive create (never overwrite)."""
    if not isinstance(record, Mapping):
        raise BaselineError("baseline record must be a mapping")
    record = dict(record)
    _validate_baseline(record, scope=record.get("scope"))  # type: ignore[arg-type]
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, sort_keys=True, indent=1) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def load_baseline(path: str, *, scope: str) -> frozenset[int]:
    """Strictly load a baseline file (size-bounded) and return its hash set."""
    _check_scope(scope, BaselineError)
    with open(path, "rb") as handle:
        raw = handle.read(MAX_BASELINE_BYTES + 1)
    if len(raw) > MAX_BASELINE_BYTES:
        raise BaselineError("baseline file too large")
    try:
        record = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=lambda pairs: reject_duplicate_keys(pairs, BaselineError))
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, BaselineError):
            raise
        raise BaselineError("baseline file is not valid UTF-8 JSON") from None
    return _validate_baseline(record, scope=scope)
