"""Strict parser and level-increase differ for the observer's optional ``weapon_levels`` block.

Producer: ``lua/autorun/pragmata_ap/weapon_levels_observer.lua``; consumer: the weapon level check source. Shape::

    {"schema": "pragmata.weapon_levels/1", "known": bool, "read_sequence": int,
     "reads": int, "error_count": int, "weapons_total": int|null,
     "weapons": [{"weapon_id": uint32, "level": int32, "unlocked": bool}, ...]}

The rows come from the ``app.WeaponManager._PurchaseWeaponMainGame`` table. ``known`` false means the read failed.
``read_sequence`` is the poll that read the block, so it is fresh only when it equals its snapshot's ``sequence``.
The differ is mode-qualified like :mod:`bridge.mission_state` and PARKs non-gameplay pairs, set changes, level
decreases and bulk changes. Never sends or grants anything.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, is_mode_qualified, is_same_boot_step, is_strict_int

__all__ = [
    "SCHEMA", "BLOCK_KEY", "LOG", "PARK", "WeaponLevelsError", "Weapon", "WeaponLevelsBlock",
    "LevelChange", "StepResult", "parse_weapon_levels", "block_from_snapshot", "parse_snapshot_block", "is_fresh",
    "diff_weapon_levels",
]

SCHEMA = "pragmata.weapon_levels/1"
BLOCK_KEY = "weapon_levels"
MAX_WEAPONS = 128        # Keep equal to CAP in weapon_levels_observer.lua.
UINT32_MAX = 0xFFFFFFFF
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1
SEQ_MAX = 2**53 - 1
LOG = "LOG"
PARK = "PARK"
_BLOCK_KEYS = frozenset({"schema", "known", "read_sequence", "reads", "error_count",
                         "weapons_total", "weapons"})
_ROW_KEYS = frozenset({"weapon_id", "level", "unlocked"})


class WeaponLevelsError(ValueError):
    """A ``weapon_levels`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class Weapon:
    weapon_id: int
    level: int
    unlocked: bool


@dataclasses.dataclass(frozen=True)
class WeaponLevelsBlock:
    known: bool
    read_sequence: int
    reads: int
    error_count: int
    weapons_total: Optional[int]
    weapons: tuple[Weapon, ...]

    def by_id(self) -> dict[int, Weapon]:
        return {w.weapon_id: w for w in self.weapons}


def parse_weapon_levels(raw: Any) -> WeaponLevelsBlock:
    """Strictly validate one decoded block; raise :class:`WeaponLevelsError`."""
    if not isinstance(raw, dict) or set(raw) != _BLOCK_KEYS:
        raise WeaponLevelsError("weapon_levels must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise WeaponLevelsError(f"weapon_levels schema must be {SCHEMA!r}")
    if not isinstance(raw["known"], bool):
        raise WeaponLevelsError("weapon_levels.known must be a bool")
    known = raw["known"]
    seq = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "weapon_levels.read_sequence", WeaponLevelsError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "weapon_levels.reads", WeaponLevelsError)
    errors = bounded_int(raw["error_count"], 0, SEQ_MAX, "weapon_levels.error_count", WeaponLevelsError)
    rows = raw["weapons"]
    if not isinstance(rows, list) or len(rows) > MAX_WEAPONS:
        raise WeaponLevelsError(f"weapon_levels.weapons must be a list of <= {MAX_WEAPONS}")
    if not known:
        if raw["weapons_total"] is not None or rows:
            raise WeaponLevelsError("unknown weapon_levels must be empty and null-valued")
        return WeaponLevelsBlock(False, seq, reads, errors, None, ())
    total = bounded_int(raw["weapons_total"], 0, MAX_WEAPONS, "weapon_levels.weapons_total", WeaponLevelsError)
    if total != len(rows):
        raise WeaponLevelsError("weapon_levels.weapons_total disagrees with weapons")
    weapons: list[Weapon] = []
    seen: set[int] = set()
    for idx, row in enumerate(rows):
        where = f"weapon_levels.weapons[{idx}]"
        if not isinstance(row, dict) or set(row) != _ROW_KEYS:
            raise WeaponLevelsError(f"{where} must be an object with exactly the weapon keys")
        wid = bounded_int(row["weapon_id"], 0, UINT32_MAX, where + ".weapon_id", WeaponLevelsError)
        if wid in seen:
            raise WeaponLevelsError("duplicate weapon_id")
        seen.add(wid)
        if not isinstance(row["unlocked"], bool):
            raise WeaponLevelsError(f"{where}.unlocked must be a bool")
        weapons.append(Weapon(wid, bounded_int(row["level"], INT32_MIN, INT32_MAX, where + ".level", WeaponLevelsError),
                              row["unlocked"]))
    return WeaponLevelsBlock(True, seq, reads, errors, total, tuple(weapons))


def parse_snapshot_block(
        snapshot: Optional[ObserverSnapshot]) -> tuple[Optional[WeaponLevelsBlock], Optional[str]]:
    """``(block, error)``: the parsed block, or ``None`` plus the error text if it is present but invalid.

    An absent block gives ``(None, None)``.
    """
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None, None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None, None
    try:
        return parse_weapon_levels(raw), None
    except WeaponLevelsError as exc:
        return None, str(exc)


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[WeaponLevelsBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    return parse_snapshot_block(snapshot)[0]


def _is_fresh_block(block: Optional[WeaponLevelsBlock], snapshot: Optional[ObserverSnapshot]) -> bool:
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    """True iff the snapshot carries a valid block that its own poll really read."""
    return _is_fresh_block(block_from_snapshot(snapshot), snapshot)


@dataclasses.dataclass(frozen=True)
class LevelChange:
    weapon_id: int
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


def diff_weapon_levels(previous: Optional[ObserverSnapshot], current: ObserverSnapshot, *,
                       max_changes: int = 3) -> StepResult:
    """Observed ``level`` increases between two fresh-read snapshots (pure).

    PARK reasons, in precedence order: not mode-qualified, discontinuity (weapon set change or a level decrease),
    bulk (more than ``max_changes`` increases). Increases are still reported for logging.
    """
    if not is_strict_int(max_changes) or max_changes < 0:
        raise ValueError("max_changes must be a non-negative int")
    cur = block_from_snapshot(current)
    if cur is None or not cur.known:
        return _skip("untrusted_current")
    prev = block_from_snapshot(previous)
    if not (_is_fresh_block(cur, current) and (previous is None or _is_fresh_block(prev, previous))):
        return _skip("stale_block")
    if previous is None or prev is None or not prev.known:
        return StepResult(None, PARK, "not_mode_qualified", (), False, False, False)
    qualified = (is_same_boot_step(previous, current) and is_mode_qualified(previous.raw)
                 and is_mode_qualified(current.raw))
    prev_weapons, cur_weapons = prev.by_id(), cur.by_id()
    discontinuity = set(prev_weapons) != set(cur_weapons)
    out: list[LevelChange] = []
    for wid in sorted(set(prev_weapons) & set(cur_weapons)):
        prev_level, cur_level = prev_weapons[wid].level, cur_weapons[wid].level
        if cur_level > prev_level:
            out.append(LevelChange(wid, prev_level, cur_level))
        elif cur_level < prev_level:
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
