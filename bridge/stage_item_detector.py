"""State-based StageItem got-state detector: a pure decision core plus a thin Journal adapter.

A bound StageItem row that is newly ``got`` is either AUTO_SENT (accepted into the Journal as a pending AP check)
or PARKED (sticky, released only by an operator). AUTO_SEND needs a mode-qualified, adjacent, collectibles-trusted
pair whose raw row diff holds only clean ``False -> True`` flips (at most ``max_auto_per_step``), with the key's
stage in both snapshots' current scenes; everything else parks with one reason from :data:`PARK_REASONS`, listed
in precedence order. Nothing here sends to AP or touches the game.
"""

from __future__ import annotations

import collections
import dataclasses
import json
import os
from typing import AbstractSet, Any, Mapping, Optional

from .ipc import ObserverSnapshot
from .journal import AcceptedEventConflict
from .snapshot_checks import is_mode_qualified_pair, is_strict_int, reject_duplicate_keys
from .stage_guid_binding import (
    EXPERIMENT_SCOPE_MAX_LEN,
    StageGuidCheckBinding,
    event_key_for,
)
from .stage_guid_match import (
    StageItemKey,
    UINT32_MAX,
    collectibles_incomplete,
    is_trustworthy_adjacent,
    match_transitions,
    observed_got_map,
)

__all__ = [
    "AUTO_SEND",
    "PARK",
    "AUTO_REASON",
    "PARK_REASONS",
    "PARK_KIND",
    "BASELINE_SCHEMA",
    "SKIPPED_UNTRUSTED_CURRENT",
    "Decision",
    "StepResult",
    "NotParkedError",
    "ParkedLocationMismatch",
    "BaselineError",
    "validate_bindings",
    "decide_step",
    "known_sets",
    "apply_step",
    "release_parked",
    "capture_baseline",
    "write_baseline",
    "load_baseline",
]

AUTO_SEND = "AUTO_SEND"
PARK = "PARK"
AUTO_REASON = "auto"

# Park reasons in precedence order: the first that applies is the one reason.
REASON_NOT_MODE_QUALIFIED = "not_mode_qualified"
REASON_STATE_DISCONTINUITY = "state_discontinuity"
REASON_BULK_CHANGE = "bulk_change"
REASON_NO_OBSERVED_TRANSITION = "no_observed_transition"
REASON_SCENE_HASHES_INCOMPLETE = "scene_hashes_incomplete"
REASON_STAGE_NOT_CURRENT = "stage_not_current"
PARK_REASONS = (
    REASON_NOT_MODE_QUALIFIED,
    REASON_STATE_DISCONTINUITY,
    REASON_BULK_CHANGE,
    REASON_NO_OBSERVED_TRANSITION,
    REASON_SCENE_HASHES_INCOMPLETE,
    REASON_STAGE_NOT_CURRENT,
)

SKIPPED_UNTRUSTED_CURRENT = "untrusted_current"

PARK_KIND = "pragmata.stage_item_parked/1"
BASELINE_SCHEMA = "pragmata.stage_item_baseline/1"

MAX_BASELINE_BYTES = 1 * 1024 * 1024
MAX_BASELINE_KEYS = 4096
MAX_BOOT_ID_LEN = 256
MAX_OPERATOR_NOTE_LEN = 1024


class NotParkedError(ValueError):
    """release_parked was asked to release a key that is not currently parked."""


class ParkedLocationMismatch(ValueError):
    """The current binding's AP location id differs from the park record's."""


class BaselineError(ValueError):
    """A baseline could not be captured, or a baseline record/file is invalid."""


@dataclasses.dataclass(frozen=True)
class Decision:
    """One per-key outcome. ``reason`` is :data:`AUTO_REASON` for AUTO_SEND,
    else exactly one of :data:`PARK_REASONS`."""

    key: StageItemKey
    ap_location_id: int
    action: str
    reason: str


@dataclasses.dataclass(frozen=True)
class StepResult:
    """Outcome of one :func:`decide_step` call (pure data)."""

    skipped: Optional[str]
    decisions: tuple[Decision, ...]
    mode_qualified: bool        # is_mode_qualified_pair(prev, cur)
    adjacent_trusted: bool      # is_trustworthy_adjacent(prev, cur)
    qualified: bool             # both of the above
    bulk: bool                  # changed_row_count > max_auto_per_step
    transition_count: int       # valid-identity False->True (0 unless qualified)
    ungot_bound_count: int      # bound True->False (counted only)
    unbound_new_got_count: int  # unbound got rows not got in prev (counted only)
    # Raw row diff (0/False unless qualified).
    discontinuity: bool = False  # any raw row added/removed or non-clean change
    changed_row_count: int = 0   # raw rows on both sides whose got changed
    rows_added: int = 0
    rows_removed: int = 0

    @property
    def auto_sends(self) -> tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.action == AUTO_SEND)

    @property
    def parks(self) -> tuple[Decision, ...]:
        return tuple(d for d in self.decisions if d.action == PARK)


def _key_sort(key: StageItemKey) -> tuple[str, int, int]:
    return (key.guid, key.stage_id, key.item_id)


def validate_bindings(bindings: Mapping[StageItemKey, int]) -> dict[StageItemKey, int]:
    """Validate a ``StageItemKey -> AP location id`` mapping as one-to-one.

    Each pair goes through :class:`StageGuidCheckBinding` (key type, positive JSON-safe AP id, bool
    rejected); a repeated AP id raises ``ValueError``.
    """
    if not isinstance(bindings, Mapping):
        raise ValueError("bindings must be a Mapping[StageItemKey, int]")
    out: dict[StageItemKey, int] = {}
    seen_ids: set[int] = set()
    for key, ap_id in bindings.items():
        binding = StageGuidCheckBinding(key, ap_id)  # raises on bad key / id
        if binding.ap_location_id in seen_ids:
            raise ValueError(f"duplicate binding ap_location_id: {ap_id!r}")
        seen_ids.add(binding.ap_location_id)
        out[binding.key] = binding.ap_location_id
    return out


def _key_set(value: AbstractSet[StageItemKey], name: str) -> frozenset[StageItemKey]:
    if not isinstance(value, AbstractSet):
        raise ValueError(f"{name} must be a set of StageItemKey")
    for key in value:
        if not isinstance(key, StageItemKey):
            raise ValueError(f"{name} must contain only StageItemKey instances")
    return frozenset(value)


def _collectibles_trusted(snapshot: Optional[ObserverSnapshot]) -> bool:
    return (
        snapshot is not None
        and snapshot.collectibles_known
        and not snapshot.collectibles_truncated
        and not collectibles_incomplete(snapshot)
    )


def _scene_hash_set(snapshot: ObserverSnapshot) -> frozenset[int]:
    """Plain uint32 ints in ``scene_current_hashes`` (bool / other dropped)."""
    return frozenset(
        h for h in snapshot.scene_current_hashes
        if is_strict_int(h) and 0 <= h <= UINT32_MAX
    )


def _hashes_incomplete(snapshot: ObserverSnapshot) -> bool:
    """True iff the raw blob marks ``scene.hashes_incomplete`` literally True."""
    raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
    scene = raw.get("scene")
    return isinstance(scene, dict) and scene.get("hashes_incomplete") is True


@dataclasses.dataclass(frozen=True)
class _RowDiff:
    discontinuity: bool
    changed_rows: int
    rows_added: int
    rows_removed: int


_NO_DIFF = _RowDiff(False, 0, 0, 0)


def _is_valid_identity(raw_key: tuple[object, object, object]) -> bool:
    try:
        StageItemKey(*raw_key)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True


def _raw_rows(snapshot: ObserverSnapshot) -> dict[tuple[object, object, object], list[object]]:
    out: dict[tuple[object, object, object], list[object]] = {}
    for row in snapshot.collectibles:
        out.setdefault((row.guid, row.stage_id, row.item_id), []).append(row.got)
    return out


def _raw_row_diff(previous: ObserverSnapshot, current: ObserverSnapshot) -> _RowDiff:
    """Diff the raw item lists keyed by the raw ``(guid, stage_id, item_id)``.

    Invalid identities and non-bool ``got`` values are included. Only a single valid-identity row going
    exactly ``False -> True`` is a clean change; every other change, and any row added or removed, is a
    discontinuity. Rows sharing one raw tuple are compared as a multiset (they are indistinguishable).
    """
    prev_rows = _raw_rows(previous)
    cur_rows = _raw_rows(current)
    discontinuity = False
    changed = added = removed = 0
    for raw_key in set(prev_rows) | set(cur_rows):
        p = prev_rows.get(raw_key, [])
        c = cur_rows.get(raw_key, [])
        if len(p) != len(c):
            discontinuity = True
            added += max(0, len(c) - len(p))
            removed += max(0, len(p) - len(c))
            continue
        if len(p) == 1:
            if p[0] is c[0]:  # got is True, False or None (validated by the IPC parser).
                continue
            changed += 1
            if not (p[0] is False and c[0] is True and _is_valid_identity(raw_key)):
                discontinuity = True
            continue
        delta = sum((collections.Counter(c) - collections.Counter(p)).values())
        if delta:
            changed += delta
            discontinuity = True
    return _RowDiff(discontinuity, changed, added, removed)


def decide_step(
    previous: Optional[ObserverSnapshot],
    current: ObserverSnapshot,
    *,
    bindings: Mapping[StageItemKey, int],
    baseline: AbstractSet[StageItemKey],
    accepted: AbstractSet[StageItemKey],
    parked: AbstractSet[StageItemKey],
    max_auto_per_step: int = 2,
) -> StepResult:
    """Decide AUTO_SEND / PARK for every newly-got bound key this step (pure).

    ``baseline``, ``accepted`` and ``parked`` are excluded from ``new``; a parked key is sticky and is
    never auto-sent here, whatever later flips occur. The caller (or :func:`apply_step`) folds the
    result into those sets.
    """
    bound = validate_bindings(bindings)
    baseline_s = _key_set(baseline, "baseline")
    accepted_s = _key_set(accepted, "accepted")
    parked_s = _key_set(parked, "parked")
    if not is_strict_int(max_auto_per_step) or max_auto_per_step < 0:
        raise ValueError("max_auto_per_step must be a non-negative int")
    if not isinstance(current, ObserverSnapshot):
        raise ValueError("current must be an ObserverSnapshot")
    if previous is not None and not isinstance(previous, ObserverSnapshot):
        raise ValueError("previous must be an ObserverSnapshot or None")

    # Never park on untrusted data.
    cur_map = observed_got_map(current) if _collectibles_trusted(current) else None
    if cur_map is None:
        return StepResult(
            skipped=SKIPPED_UNTRUSTED_CURRENT, decisions=(),
            mode_qualified=False, adjacent_trusted=False, qualified=False,
            bulk=False, transition_count=0, ungot_bound_count=0,
            unbound_new_got_count=0,
        )

    prev_map = observed_got_map(previous) if _collectibles_trusted(previous) else None

    new = [
        key for key, got in cur_map.items()
        if got is True and key in bound
        and key not in baseline_s and key not in accepted_s and key not in parked_s
    ]

    mode_ok = is_mode_qualified_pair(previous, current)
    adjacent = is_trustworthy_adjacent(previous, current)
    qualified = mode_ok and adjacent

    transitions = (
        frozenset(match_transitions(previous, current, cur_map.keys()))
        if qualified else frozenset()
    )
    # The raw diff covers all rows, invalid identities included: a discontinuity blocks AUTO, and more
    # changed rows than the budget is bulk.
    diff = _raw_row_diff(previous, current) if qualified else _NO_DIFF
    bulk = max(diff.changed_rows, len(transitions)) > max_auto_per_step

    scene_incomplete = _hashes_incomplete(current) or (
        previous is not None and _hashes_incomplete(previous)
    )
    stages_both = (
        _scene_hash_set(previous) & _scene_hash_set(current)
        if previous is not None else frozenset()
    )

    decisions: list[Decision] = []
    for key in sorted(new, key=_key_sort):
        if not qualified:
            reason = REASON_NOT_MODE_QUALIFIED
        elif diff.discontinuity:
            reason = REASON_STATE_DISCONTINUITY
        elif bulk:
            reason = REASON_BULK_CHANGE
        elif key not in transitions:
            reason = REASON_NO_OBSERVED_TRANSITION
        elif scene_incomplete:
            reason = REASON_SCENE_HASHES_INCOMPLETE
        elif key.stage_id not in stages_both:
            reason = REASON_STAGE_NOT_CURRENT
        else:
            reason = AUTO_REASON
        action = AUTO_SEND if reason == AUTO_REASON else PARK
        decisions.append(Decision(key, bound[key], action, reason))

    # Counts only.
    ungot = 0
    unbound_new = 0
    for key, got in cur_map.items():
        prev_got = prev_map.get(key) if prev_map is not None else None
        if key in bound:
            if got is False and prev_got is True:
                ungot += 1
        elif got is True and prev_got is not True:
            unbound_new += 1

    return StepResult(
        skipped=None, decisions=tuple(decisions), mode_qualified=mode_ok,
        adjacent_trusted=adjacent, qualified=qualified, bulk=bulk,
        transition_count=len(transitions), ungot_bound_count=ungot,
        unbound_new_got_count=unbound_new, discontinuity=diff.discontinuity,
        changed_row_count=diff.changed_rows, rows_added=diff.rows_added,
        rows_removed=diff.rows_removed,
    )


# Journal adapter.
def _parse_park_detail(detail: object) -> Optional[dict[str, Any]]:
    if not isinstance(detail, str):
        return None
    try:
        data = json.loads(detail)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _park_index(journal: Any) -> list[dict[str, Any]]:
    """Every parseable :data:`PARK_KIND` entry (any scope), in id order.

    Each item: ``id``, ``scope``, ``event_key`` and ``ap_location_id`` (a plain int, or ``None`` if the
    record lacks a usable one).
    """
    out: list[dict[str, Any]] = []
    for entry in journal.quarantine_entries():
        if entry.get("kind") != PARK_KIND:
            continue
        data = _parse_park_detail(entry.get("detail"))
        if data is None:
            continue
        scope, event_key = data.get("scope"), data.get("event_key")
        if not isinstance(scope, str) or not isinstance(event_key, str):
            continue
        ap_id = data.get("ap_location_id")
        out.append({"id": int(entry["id"]), "scope": scope, "event_key": event_key,
                    "ap_location_id": ap_id if is_strict_int(ap_id) else None})
    return out


def _scope_parks(index: list[dict[str, Any]], scope: str) -> dict[str, list[dict[str, Any]]]:
    """``{event_key: [park index items]}`` for this scope's park entries."""
    out: dict[str, list[dict[str, Any]]] = {}
    for park in index:
        if park["scope"] == scope:
            out.setdefault(park["event_key"], []).append(park)
    return out


def _park_entries(journal: Any, scope: str) -> dict[str, list[dict[str, Any]]]:
    return _scope_parks(_park_index(journal), scope)


def known_sets(
    journal: Any, scope: str, bindings: Mapping[StageItemKey, int]
) -> tuple[frozenset[StageItemKey], frozenset[StageItemKey]]:
    """Return ``(accepted, parked)`` key sets for ``scope`` from the Journal.

    accepted: ``event_key_for(scope, key)`` is accepted. parked: a :data:`PARK_KIND` quarantine entry
    names this scope and event_key and the key is not accepted (a released key is accepted, hence no
    longer parked).
    """
    bound = validate_bindings(bindings)
    return _known_sets(journal, scope, bound, _park_entries(journal, scope))


def _known_sets(
    journal: Any, scope: str, bound: Mapping[StageItemKey, int],
    parks: Mapping[str, Any],
) -> tuple[frozenset[StageItemKey], frozenset[StageItemKey]]:
    accepted: set[StageItemKey] = set()
    parked: set[StageItemKey] = set()
    for key in bound:
        event_key = event_key_for(scope, key)  # Validates the scope.
        if journal.is_event_accepted(event_key):
            accepted.add(key)
        elif event_key in parks:
            parked.add(key)
    return frozenset(accepted), frozenset(parked)


def _check_boot_seq(boot_id: object, sequence: object) -> None:
    if not isinstance(boot_id, str) or not boot_id or len(boot_id) > MAX_BOOT_ID_LEN:
        raise ValueError("boot_id must be a nonempty bounded string")
    if not is_strict_int(sequence) or sequence < 1:
        raise ValueError("sequence must be an int >= 1")


def _compact(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def apply_step(
    journal: Any,
    scope: str,
    step: StepResult,
    bindings: Mapping[StageItemKey, int],
    *,
    boot_id: str,
    sequence: int,
) -> dict[str, int]:
    """Persist one :class:`StepResult` (idempotent). Returns counts.

    The batch is validated and planned before any write, so an inconsistent decision (ValueError) or an AUTO key
    already accepted under another location (AcceptedEventConflict) writes nothing. A key parked in any scope
    (by key or location id) is never accepted here, even if a stale step says AUTO.
    """
    if not isinstance(step, StepResult):
        raise ValueError("step must be a StepResult")
    bound = validate_bindings(bindings)
    _check_boot_seq(boot_id, sequence)
    counts = {
        "auto_new": 0, "auto_repeat": 0, "auto_blocked_parked": 0,
        "park_new": 0, "park_existing": 0, "park_skipped_accepted": 0,
    }
    if step.skipped is not None or not step.decisions:
        return counts

    seen: set[StageItemKey] = set()
    for d in step.decisions:
        if not isinstance(d, Decision):
            raise ValueError("step.decisions must contain only Decision instances")
        if d.key not in bound or bound[d.key] != d.ap_location_id:
            raise ValueError(f"decision does not match bindings: {d.key!r}")
        if d.key in seen:
            raise ValueError(f"duplicate decision for key: {d.key!r}")
        seen.add(d.key)
        if d.action == AUTO_SEND:
            if (d.reason != AUTO_REASON or step.qualified is not True
                    or step.bulk or step.discontinuity):
                raise ValueError(f"inconsistent AUTO_SEND decision: {d.key!r}")
        elif d.action == PARK:
            if d.reason not in PARK_REASONS:
                raise ValueError(f"unknown park reason {d.reason!r}")
        else:
            raise ValueError(f"unknown decision action {d.action!r}")

    # Plan against the Journal with reads only; a conflict raises here.
    index = _park_index(journal)
    accepted, parked = _known_sets(journal, scope, bound, _scope_parks(index, scope))
    parked_locations = frozenset(
        p["ap_location_id"] for p in index
        if p["ap_location_id"] is not None and not journal.is_event_accepted(p["event_key"])
    )
    plan: list[tuple[str, str, Decision]] = []
    for d in step.decisions:
        event_key = event_key_for(scope, d.key)
        if d.action == AUTO_SEND:
            if d.key in accepted:
                existing = journal.accepted_event(event_key)
                if existing is None or existing.location_id != d.ap_location_id:
                    raise AcceptedEventConflict(
                        f"event already accepted for another location: {d.key!r}")
                counts["auto_repeat"] += 1
            elif d.key in parked or d.ap_location_id in parked_locations:
                counts["auto_blocked_parked"] += 1
            else:
                plan.append((AUTO_SEND, event_key, d))
        elif d.key in accepted:
            counts["park_skipped_accepted"] += 1
        elif d.key in parked:
            counts["park_existing"] += 1
        else:
            plan.append((PARK, event_key, d))

    for action, event_key, d in plan:
        if action == AUTO_SEND:
            detail = _compact({"reason": AUTO_REASON, "boot_id": boot_id,
                               "sequence": sequence})
            if journal.accept_event_and_mark_pending(
                    event_key, d.ap_location_id, detail=detail):
                counts["auto_new"] += 1
            else:
                counts["auto_repeat"] += 1
        else:
            journal.quarantine(PARK_KIND, _compact({
                "schema": PARK_KIND, "scope": scope, "event_key": event_key,
                "guid": d.key.guid, "stage_id": d.key.stage_id,
                "item_id": d.key.item_id, "ap_location_id": d.ap_location_id,
                "reason": d.reason, "boot_id": boot_id, "sequence": sequence,
            }))
            counts["park_new"] += 1
    return counts


def release_parked(
    journal: Any,
    scope: str,
    key: StageItemKey,
    bindings: Mapping[StageItemKey, int],
    *,
    operator_note: str,
) -> bool:
    """Operator release of one currently parked key into an accepted event.

    Raises :class:`NotParkedError` if the key is unbound, never parked, or already accepted, and
    :class:`ParkedLocationMismatch` if any of the key's park entries records an AP location id other
    than the current binding's (or none). Returns the ``accept_event_and_mark_pending`` result.
    """
    bound = validate_bindings(bindings)
    if not isinstance(key, StageItemKey) or key not in bound:
        raise NotParkedError("key is not bound")
    if (not isinstance(operator_note, str) or not operator_note.strip()
            or len(operator_note) > MAX_OPERATOR_NOTE_LEN):
        raise ValueError("operator_note must be a nonblank bounded string")
    event_key = event_key_for(scope, key)
    if journal.is_event_accepted(event_key):
        raise NotParkedError("key is already accepted, not parked")
    parks = _park_entries(journal, scope).get(event_key)
    if not parks:
        raise NotParkedError("key is not parked")
    if {p["ap_location_id"] for p in parks} != {bound[key]}:
        raise ParkedLocationMismatch(
            "park record ap_location_id differs from the current binding")
    detail = _compact({"reason": "operator_release", "operator_note": operator_note,
                       "park_entry_ids": sorted(p["id"] for p in parks)})
    return journal.accept_event_and_mark_pending(event_key, bound[key], detail=detail)


# Bind baseline.
def _check_scope(scope: object) -> str:
    if (not isinstance(scope, str) or not scope.strip()
            or len(scope) > EXPERIMENT_SCOPE_MAX_LEN):
        raise BaselineError("scope must be a nonblank bounded string")
    return scope


def capture_baseline(
    previous: Optional[ObserverSnapshot],
    current: ObserverSnapshot,
    bindings: Mapping[StageItemKey, int],
    scope: str,
) -> dict[str, Any]:
    """Baseline record of the bound keys that are got (``True``) in both snapshots.

    A key that flips inside the bind pair stays out of the baseline, so the next step parks it instead
    of absorbing a pickup made at bind time. Requires a mode-qualified, collectibles-trustworthy
    adjacent pair and unambiguous got maps on both sides; otherwise raises :class:`BaselineError`.
    """
    _check_scope(scope)
    bound = validate_bindings(bindings)
    if not (is_mode_qualified_pair(previous, current)
            and is_trustworthy_adjacent(previous, current)):
        raise BaselineError("baseline requires a mode-qualified trustworthy pair")
    prev_map = observed_got_map(previous)
    cur_map = observed_got_map(current)
    if prev_map is None or cur_map is None:
        raise BaselineError("collectibles have a duplicated identity")
    got = sorted((k for k, g in cur_map.items()
                  if g is True and prev_map.get(k) is True and k in bound),
                 key=_key_sort)
    record = {
        "schema": BASELINE_SCHEMA,
        "scope": scope,
        "boot_id": current.boot_id,
        "sequence": current.sequence,
        "got_keys": [[k.guid, k.stage_id, k.item_id] for k in got],
    }
    _validate_baseline_record(record, scope=scope)
    return record


def _validate_baseline_record(record: object, *, scope: str) -> frozenset[StageItemKey]:
    if not isinstance(record, dict) or set(record) != {
            "schema", "scope", "boot_id", "sequence", "got_keys"}:
        raise BaselineError("baseline record fields invalid")
    if record["schema"] != BASELINE_SCHEMA:
        raise BaselineError("baseline schema mismatch")
    if record["scope"] != _check_scope(scope):
        raise BaselineError("baseline scope mismatch")
    try:
        _check_boot_seq(record["boot_id"], record["sequence"])
    except ValueError as exc:
        raise BaselineError(str(exc)) from None
    rows = record["got_keys"]
    if not isinstance(rows, list) or len(rows) > MAX_BASELINE_KEYS:
        raise BaselineError("baseline got_keys invalid or too many")
    keys: list[StageItemKey] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise BaselineError("baseline got_keys row invalid")
        try:
            keys.append(StageItemKey(row[0], row[1], row[2]))
        except ValueError as exc:
            raise BaselineError(f"baseline key invalid: {exc}") from None
    if keys != sorted(set(keys), key=_key_sort):
        raise BaselineError("baseline got_keys must be sorted and unique")
    return frozenset(keys)


def write_baseline(path: str, record: Mapping[str, Any]) -> None:
    """Write a validated baseline record with exclusive create (never overwrite)."""
    if not isinstance(record, Mapping):
        raise BaselineError("baseline record must be a mapping")
    record = dict(record)
    _validate_baseline_record(record, scope=record.get("scope"))  # type: ignore[arg-type]
    text = json.dumps(record, sort_keys=True, indent=1) + "\n"
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def load_baseline(path: str, *, scope: str) -> frozenset[StageItemKey]:
    """Strictly load a baseline file (size-bounded) and return its key set."""
    _check_scope(scope)
    if os.path.getsize(path) > MAX_BASELINE_BYTES:
        raise BaselineError("baseline file too large")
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
    return _validate_baseline_record(record, scope=scope)
