"""Strict parser and level-increase differ for the observer's opt-in ``enhance_levels`` block.

Producer: ``lua/autorun/pragmata_ap/enhance_levels_observer.lua``; consumer: the enhance level check source. Shape::

    {"schema": "pragmata.enhance_levels/1", "known": bool, "version": int|null,
     "read_sequence": int, "reads": int, "error_count": int, "last_error": str(<=256)|null,
     "perks_total": int|null,
     "perks": [{"perk_id": uint32, "level": int32, "unlocked": bool}, ...]}  # strictly by perk_id

Rows are the raw ``_ID``/``_Level``/``_Unlock`` of ``app.EnhanceManager._EquipmentPerkMainGame._PossessionPerkDict``.
``known`` false means the read failed (``last_error`` says why). ``read_sequence`` is the poll that read the block,
so it is fresh only when it equals its snapshot's ``sequence``. The differ is mode-qualified like
:mod:`bridge.weapon_levels`. Never sends or grants anything.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, is_mode_qualified, is_same_boot_step, is_strict_int

__all__ = [
    "SCHEMA", "BLOCK_KEY", "LOG", "PARK", "MAX_PERKS", "EnhanceLevelsError", "Perk",
    "EnhanceLevelsBlock", "LevelChange", "StepResult", "parse_enhance_levels",
    "block_from_snapshot", "is_fresh", "diff_enhance_levels",
]

SCHEMA = "pragmata.enhance_levels/1"
BLOCK_KEY = "enhance_levels"
MAX_PERKS = 512  # Keep equal to MAX_ENTRIES in enhance_levels_observer.lua.
MAX_ERROR_LEN = 256
UINT32_MAX = 0xFFFFFFFF
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1
SEQ_MAX = 2**53 - 1
LOG = "LOG"
PARK = "PARK"
_BLOCK_KEYS = frozenset({"schema", "known", "version", "read_sequence", "reads", "error_count",
                         "last_error", "perks_total", "perks"})
_ROW_KEYS = frozenset({"perk_id", "level", "unlocked"})


class EnhanceLevelsError(ValueError):
    """An ``enhance_levels`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class Perk:
    perk_id: int
    level: int
    unlocked: bool


@dataclasses.dataclass(frozen=True)
class EnhanceLevelsBlock:
    known: bool
    version: Optional[int]
    read_sequence: int
    reads: int
    error_count: int
    last_error: Optional[str]
    perks_total: Optional[int]
    perks: tuple[Perk, ...]
    resolved_names: Optional[str] = None

    def by_id(self) -> dict[int, Perk]:
        return {p.perk_id: p for p in self.perks}


def parse_enhance_levels(raw: Any) -> EnhanceLevelsBlock:
    """Strictly validate one decoded block; raise :class:`EnhanceLevelsError`."""
    if not isinstance(raw, dict) or set(raw) - {"resolved_names"} != _BLOCK_KEYS:
        raise EnhanceLevelsError("enhance_levels must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise EnhanceLevelsError(f"enhance_levels schema must be {SCHEMA!r}")
    if not isinstance(raw["known"], bool):
        raise EnhanceLevelsError("enhance_levels.known must be a bool")
    known = raw["known"]
    seq = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "enhance_levels.read_sequence", EnhanceLevelsError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "enhance_levels.reads", EnhanceLevelsError)
    errors = bounded_int(raw["error_count"], 0, SEQ_MAX, "enhance_levels.error_count", EnhanceLevelsError)
    last_error = raw["last_error"]
    if last_error is not None and (not isinstance(last_error, str)
                                   or len(last_error) > MAX_ERROR_LEN):
        raise EnhanceLevelsError(f"enhance_levels.last_error must be null or a string of <= {MAX_ERROR_LEN}")
    resolved = raw.get("resolved_names")
    if resolved is not None and (not isinstance(resolved, str) or len(resolved) > 512):
        raise EnhanceLevelsError("enhance_levels.resolved_names must be null or a string of <= 512")
    rows = raw["perks"]
    if not isinstance(rows, list) or len(rows) > MAX_PERKS:
        raise EnhanceLevelsError(f"enhance_levels.perks must be a list of <= {MAX_PERKS}")
    if not known:
        if raw["version"] is not None or raw["perks_total"] is not None or rows:
            raise EnhanceLevelsError("unknown enhance_levels must be empty and null-valued")
        return EnhanceLevelsBlock(False, None, seq, reads, errors, last_error, None, (), resolved)
    version = bounded_int(raw["version"], 0, INT32_MAX, "enhance_levels.version", EnhanceLevelsError)
    total = bounded_int(raw["perks_total"], 0, MAX_PERKS, "enhance_levels.perks_total", EnhanceLevelsError)
    if total != len(rows):
        raise EnhanceLevelsError("enhance_levels.perks_total disagrees with perks")
    perks: list[Perk] = []
    prev = -1
    for idx, row in enumerate(rows):
        where = f"enhance_levels.perks[{idx}]"
        if not isinstance(row, dict) or set(row) != _ROW_KEYS:
            raise EnhanceLevelsError(f"{where} must be an object with exactly the perk keys")
        pid = bounded_int(row["perk_id"], 0, UINT32_MAX, where + ".perk_id", EnhanceLevelsError)
        if pid <= prev:
            raise EnhanceLevelsError("enhance_levels.perks must be strictly ascending by perk_id")
        prev = pid
        if not isinstance(row["unlocked"], bool):
            raise EnhanceLevelsError(f"{where}.unlocked must be a bool")
        perks.append(Perk(pid, bounded_int(row["level"], INT32_MIN, INT32_MAX, where + ".level", EnhanceLevelsError),
                          row["unlocked"]))
    return EnhanceLevelsBlock(True, version, seq, reads, errors, last_error, total, tuple(perks), resolved)


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[EnhanceLevelsBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_enhance_levels(raw)
    except EnhanceLevelsError:
        return None


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    """True iff the snapshot carries a valid block that its own poll really read."""
    block = block_from_snapshot(snapshot)
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


@dataclasses.dataclass(frozen=True)
class LevelChange:
    perk_id: int
    old: int
    new: int


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]            # untrusted_current | stale_block | None
    action: str                       # LOG | PARK
    reason: str                       # "ok" or the park reason
    increases: tuple[LevelChange, ...]
    mode_qualified: bool
    discontinuity: bool
    bulk: bool


def _skip(reason: str) -> StepResult:
    return StepResult(reason, PARK, reason, (), False, False, False)


def diff_enhance_levels(previous: Optional[ObserverSnapshot], current: ObserverSnapshot, *,
                        max_changes: int = 3) -> StepResult:
    """Observed raw ``level`` increases between two fresh-read snapshots (pure).

    PARK reasons, in precedence order: not mode-qualified, discontinuity (a perk appearing or disappearing, a level
    decrease or a revoked unlock), bulk (more than ``max_changes`` increases). A newly present perk is a
    discontinuity, not a level increase.
    """
    if not is_strict_int(max_changes) or max_changes < 0:
        raise ValueError("max_changes must be a non-negative int")
    cur = block_from_snapshot(current)
    if cur is None or not cur.known:
        return _skip("untrusted_current")
    prev = block_from_snapshot(previous)
    if not (is_fresh(current) and (previous is None or is_fresh(previous))):
        return _skip("stale_block")
    if previous is None or prev is None or not prev.known:
        return StepResult(None, PARK, "not_mode_qualified", (), False, False, False)
    qualified = (is_same_boot_step(previous, current) and is_mode_qualified(previous.raw)
                 and is_mode_qualified(current.raw))
    prev_perks, cur_perks = prev.by_id(), cur.by_id()
    discontinuity = set(prev_perks) != set(cur_perks)
    out: list[LevelChange] = []
    for pid in sorted(set(prev_perks) & set(cur_perks)):
        prev_level, cur_level = prev_perks[pid].level, cur_perks[pid].level
        if cur_level > prev_level:
            out.append(LevelChange(pid, prev_level, cur_level))
        elif cur_level < prev_level or (prev_perks[pid].unlocked and not cur_perks[pid].unlocked):
            discontinuity = True
    bulk = len(out) > max_changes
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
