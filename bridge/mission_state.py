"""Strict parser and transition differ for the observer's optional ``mission_state`` block.

Producer: ``lua/autorun/pragmata_ap/mission_state_observer.lua``; consumer: the mission check source. Shape::

    {"schema": "pragmata.mission_state/1", "known": bool, "version": int|null,
     "incomplete": bool, "truncated": bool, "read_sequence": int, "reads": int,
     "error_count": int, "missions_total": int|null, "digest": "8hex"|null,
     "missions": [{"mission_id": uint32, "kind_hash": uint32, "total_clear": int,
                   "clear_at_cleared": int, "total_fail": int|null,
                   "fail_at_cleared": int|null, "record_time_ms": int|null,
                   "record_score_milli": int|null}, ...]}

``mission_id`` is the database Unit.Hash (the catalog mission id). ``known`` false means the read failed
(everything null or empty, ``incomplete`` true). ``read_sequence`` is the poll that read the block, so the block is
fresh only when it equals its snapshot's ``sequence``. ``digest`` is ``h = (h*31 + byte) % 2**32`` over
``"<mission_id>\\n"`` in emission order.

The differ is mode-qualified like :mod:`bridge.chapter_state`: it reports transitions, but PARKs the step unless
both sides are in known gameplay (or a same-boot step with a readable inventory) with no discontinuity or bulk
change. Never sends or grants anything.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, inventory_is_readable, is_mode_qualified, is_same_boot_step, is_strict_int

__all__ = [
    "SCHEMA", "BLOCK_KEY", "LOG", "PARK", "MissionStateError", "Mission", "MissionStateBlock",
    "Transition", "StepResult", "mission_digest", "parse_mission_state", "block_from_snapshot",
    "is_fresh", "diff_mission_state", "first_clears",
]

SCHEMA = "pragmata.mission_state/1"
BLOCK_KEY = "mission_state"
MAX_MISSIONS = 128
UINT32_MAX = 0xFFFFFFFF
INT32_MAX = 0x7FFFFFFF
MILLI_MAX = 10**12
SEQ_MAX = 2**53 - 1
LOG = "LOG"
PARK = "PARK"
_BLOCK_KEYS = frozenset({"schema", "known", "version", "incomplete", "truncated", "read_sequence",
                         "reads", "error_count", "missions_total", "digest", "missions"})
_MISSION_KEYS = frozenset({"mission_id", "kind_hash", "total_clear", "clear_at_cleared",
                           "total_fail", "fail_at_cleared", "record_time_ms",
                           "record_score_milli"})
_OPTIONAL = ("total_fail", "fail_at_cleared", "record_time_ms", "record_score_milli")
_HEX8 = re.compile(r"^[0-9a-f]{8}$")


class MissionStateError(ValueError):
    """A ``mission_state`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class Mission:
    mission_id: int
    kind_hash: int
    total_clear: int
    clear_at_cleared: int
    total_fail: Optional[int]
    fail_at_cleared: Optional[int]
    record_time_ms: Optional[int]
    record_score_milli: Optional[int]


@dataclasses.dataclass(frozen=True)
class MissionStateBlock:
    known: bool
    version: Optional[int]
    incomplete: bool
    truncated: bool
    read_sequence: int
    reads: int
    error_count: int
    missions_total: Optional[int]
    digest: Optional[str]
    missions: tuple[Mission, ...]

    def by_id(self) -> dict[int, Mission]:
        return {m.mission_id: m for m in self.missions}


def mission_digest(ids: "list[int] | tuple[int, ...]") -> str:
    """The observer's stable digest of an ordered mission-id list."""
    h = 0
    for i in ids:
        for b in f"{i}\n".encode("ascii"):
            h = (h * 31 + b) % 2**32
    return f"{h:08x}"


def parse_mission_state(raw: Any) -> MissionStateBlock:
    """Strictly validate one decoded block; raise :class:`MissionStateError`."""
    if not isinstance(raw, dict) or set(raw) != _BLOCK_KEYS:
        raise MissionStateError("mission_state must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise MissionStateError(f"mission_state schema must be {SCHEMA!r}")
    for name in ("known", "incomplete", "truncated"):
        if not isinstance(raw[name], bool):
            raise MissionStateError(f"mission_state.{name} must be a bool")
    known, incomplete, truncated = raw["known"], raw["incomplete"], raw["truncated"]
    read_sequence = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "mission_state.read_sequence", MissionStateError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "mission_state.reads", MissionStateError)
    error_count = bounded_int(raw["error_count"], 0, SEQ_MAX, "mission_state.error_count", MissionStateError)
    rows = raw["missions"]
    if not isinstance(rows, list) or len(rows) > MAX_MISSIONS:
        raise MissionStateError(f"mission_state.missions must be a list of <= {MAX_MISSIONS}")
    if not known:
        if (raw["version"] is not None or raw["missions_total"] is not None
                or raw["digest"] is not None or rows or not incomplete or truncated):
            raise MissionStateError("unknown mission_state must be empty, incomplete and null-valued")
        return MissionStateBlock(False, None, True, False, read_sequence, reads, error_count,
                                 None, None, ())
    version = bounded_int(raw["version"], 0, INT32_MAX, "mission_state.version", MissionStateError)
    total = bounded_int(raw["missions_total"], 0, MAX_MISSIONS, "mission_state.missions_total", MissionStateError)
    digest = raw["digest"]
    if not isinstance(digest, str) or not _HEX8.match(digest):
        raise MissionStateError("mission_state.digest must be 8 lowercase hex digits")
    if len(rows) != total:
        raise MissionStateError("mission_state.missions_total disagrees with missions")
    if truncated and not incomplete:
        raise MissionStateError("truncated mission_state must be incomplete")
    missions: list[Mission] = []
    seen: set[int] = set()
    for idx, row in enumerate(rows):
        where = f"mission_state.missions[{idx}]"
        if not isinstance(row, dict) or set(row) != _MISSION_KEYS:
            raise MissionStateError(f"{where} must be an object with exactly the mission keys")
        mid = bounded_int(row["mission_id"], 0, UINT32_MAX, where + ".mission_id", MissionStateError)
        if mid in seen:
            raise MissionStateError("duplicate mission_id")
        seen.add(mid)
        opt = {}
        for key in _OPTIONAL:
            v = row[key]
            hi = MILLI_MAX if key.startswith("record") else INT32_MAX
            opt[key] = None if v is None else bounded_int(v, 0, hi, f"{where}.{key}", MissionStateError)
        missions.append(Mission(
            mid, bounded_int(row["kind_hash"], 0, UINT32_MAX, where + ".kind_hash", MissionStateError),
            bounded_int(row["total_clear"], 0, INT32_MAX, where + ".total_clear", MissionStateError),
            bounded_int(row["clear_at_cleared"], 0, INT32_MAX, where + ".clear_at_cleared", MissionStateError),
            opt["total_fail"], opt["fail_at_cleared"], opt["record_time_ms"],
            opt["record_score_milli"]))
    if mission_digest([m.mission_id for m in missions]) != digest:
        raise MissionStateError("mission_state.digest disagrees with missions")
    return MissionStateBlock(True, version, incomplete, truncated, read_sequence, reads,
                             error_count, total, digest, tuple(missions))


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[MissionStateBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_mission_state(raw)
    except MissionStateError:
        return None


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    """True iff the snapshot carries a valid block that its own poll really read."""
    block = block_from_snapshot(snapshot)
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


@dataclasses.dataclass(frozen=True)
class Transition:
    kind: str                 # clear | fail | record_time | record_score
    mission_id: int
    old: Optional[int]
    new: Optional[int]


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]            # untrusted_current | stale_block | None
    action: str                       # LOG | PARK
    reason: str                       # "ok" or the park reason
    transitions: tuple[Transition, ...]
    mode_qualified: bool
    discontinuity: bool
    bulk: bool
    tolerant: bool = False            # accepted as a same-boot, non-playable step


def _skip(reason: str) -> StepResult:
    return StepResult(reason, PARK, reason, (), False, False, False)


def is_qualified_step(prev: ObserverSnapshot, cur: ObserverSnapshot) -> bool:
    return (is_same_boot_step(prev, cur) and is_mode_qualified(prev.raw)
            and is_mode_qualified(cur.raw))


def diff_mission_state(previous: Optional[ObserverSnapshot], current: ObserverSnapshot, *,
                       max_changes: int = 3) -> StepResult:
    """Observed mission-counter transitions between two fresh-read snapshots (pure).

    ``clear`` / ``fail`` = ``total_clear`` / ``total_fail`` increased; ``record_*`` = the record changed
    (informational). PARK reasons, in precedence order: not mode-qualified, discontinuity (mission set or digest
    change, incomplete or truncated read, counter decrease), bulk (more than ``max_changes`` transitions).
    """
    if not is_strict_int(max_changes) or max_changes < 0:
        raise ValueError("max_changes must be a non-negative int")
    cur = block_from_snapshot(current)
    if cur is None or not cur.known:
        return _skip("untrusted_current")
    prev = block_from_snapshot(previous)
    if not (is_fresh(current) and (previous is None or is_fresh(previous))):
        return _skip("stale_block")
    if prev is None or not prev.known:
        return StepResult(None, PARK, "not_mode_qualified", (), False, False, False)
    assert previous is not None
    qualified = is_qualified_step(previous, current)
    prev_missions, cur_missions = prev.by_id(), cur.by_id()
    discontinuity = (set(prev_missions) != set(cur_missions) or prev.digest != cur.digest or prev.incomplete
                     or cur.incomplete or prev.truncated or cur.truncated)
    out: list[Transition] = []
    for mid in sorted(set(prev_missions) & set(cur_missions)):
        before, after = prev_missions[mid], cur_missions[mid]
        for kind, pv, cv in (("clear", before.total_clear, after.total_clear),
                             ("fail", before.total_fail, after.total_fail)):
            if pv is None or cv is None:
                continue
            if cv > pv:
                out.append(Transition(kind, mid, pv, cv))
            elif cv < pv:
                discontinuity = True
        if before.total_clear > 0 and after.clear_at_cleared < before.clear_at_cleared:
            discontinuity = True
        for kind, pv, cv in (("record_time", before.record_time_ms, after.record_time_ms),
                             ("record_score", before.record_score_milli, after.record_score_milli)):
            if pv is not None and cv is not None and pv != cv:
                out.append(Transition(kind, mid, pv, cv))
    n_main = sum(1 for t in out if t.kind in ("clear", "fail"))
    bulk = n_main > max_changes
    if not qualified and not discontinuity and not bulk and is_same_boot_step(previous, current) \
            and inventory_is_readable(previous.raw) and inventory_is_readable(current.raw):
        # Same-boot, non-playable frame (e.g. leaving a Training Simulation).
        return StepResult(None, LOG, "ok", tuple(out), True, False, False, True)
    if not qualified:
        reason = "not_mode_qualified"
    elif discontinuity:
        reason = "state_discontinuity"
    elif bulk:
        reason = "bulk_change"
    else:
        reason = "ok"
    return StepResult(None, LOG if reason == "ok" else PARK, reason, tuple(out), qualified,
                      discontinuity, bulk)


def first_clears(step: StepResult) -> tuple[int, ...]:
    """Mission ids whose first main clear (``total_clear`` 0 -> >=1) this LOGged step shows."""
    if step.skipped is not None or step.action != LOG:
        return ()
    return tuple(t.mission_id for t in step.transitions
                 if t.kind == "clear" and t.old == 0 and t.new is not None and t.new >= 1)
