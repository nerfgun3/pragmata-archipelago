"""Small checks shared by the observer-snapshot diff modules.

Generic helpers (is_strict_int, reject_duplicate_keys, is_same_boot_step) plus a pure predicate: is a snapshot
pair mode-qualified, i.e. do both adjacent same-boot snapshots report the in-gameplay ``game_mode``? Loading
steps can flip collectible flags while neither side is in gameplay; this excludes them. Fails closed: any
missing or malformed value returns False. Paused snapshots qualify; the predicate says nothing about pickups.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:  # bridge.ipc itself uses is_strict_int, so it cannot be imported here at runtime.
    from .ipc import ObserverSnapshot

__all__ = [
    "REQUIRED_STATUS",
    "REQUIRED_MANAGER_TYPE",
    "REQUIRED_IN_GAME_MODE_TYPE",
    "REQUIRED_PHASE_TYPE",
    "REQUIRED_PHASE",
    "is_mode_qualified",
    "is_mode_qualified_pair",
    "is_same_boot_step",
    "bounded_int",
    "inventory_is_readable",
    "is_strict_int",
    "reject_duplicate_keys",
]

# In-gameplay values required on both sides.
REQUIRED_STATUS = "ok"
REQUIRED_MANAGER_TYPE = "app.MainModeManager"
REQUIRED_IN_GAME_MODE_TYPE = "app.InGameMode"
REQUIRED_PHASE_TYPE = "app.InGameMode.InGameModePhase"
REQUIRED_PHASE = 20


def is_strict_int(value: Any) -> bool:
    """True for a real ``int``; a ``bool`` does not count.

    ``isinstance(True, int)`` is True in Python, so a JSON ``true`` would otherwise pass as the number 1.
    """
    return isinstance(value, int) and not isinstance(value, bool)


def bounded_int(value: object, lo: int, hi: int, what: str, error_type: type[Exception] = ValueError) -> int:
    """Return ``value`` if it is a real ``int`` (no ``bool``) within ``[lo, hi]``, else raise ``error_type``."""
    if not is_strict_int(value) or not lo <= value <= hi:  # type: ignore[operator]
        raise error_type(f"{what} must be an int in [{lo}, {hi}]")
    return value  # type: ignore[return-value]


def inventory_is_readable(raw: Any) -> bool:
    """True when the raw snapshot's inventory section is known and lists at least one resource."""
    inv = raw.get("inventory") if isinstance(raw, dict) else None
    return (isinstance(inv, dict) and inv.get("known") is True
            and isinstance(inv.get("resources"), list) and len(inv["resources"]) > 0)


def reject_duplicate_keys(
    pairs: list[tuple[str, Any]], error_type: type[Exception] = ValueError
) -> dict[str, Any]:
    """``json.loads`` ``object_pairs_hook`` that refuses a repeated key in one object.

    The default dict construction would silently keep the last value, which hides a malformed or
    tampered file. ``error_type`` is the exception raised.
    """
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise error_type(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def is_same_boot_step(prev: "ObserverSnapshot", cur: "ObserverSnapshot") -> bool:
    """True when both snapshots come from the same boot and ``cur`` is later than ``prev``.

    Needs a non-empty ``boot_id`` shared by both and integer sequence numbers (``bool`` rejected) with
    ``cur.sequence > prev.sequence``. Unlike :func:`is_mode_qualified_pair` the step may skip sequence
    numbers.
    """
    if not (isinstance(prev.boot_id, str) and prev.boot_id and prev.boot_id == cur.boot_id):
        return False
    return (is_strict_int(prev.sequence) and is_strict_int(cur.sequence)
            and cur.sequence > prev.sequence)


def is_mode_qualified(raw: Any) -> bool:
    """True iff the raw ``game_mode`` object is an in-gameplay observation matching every required field.

    No value is coerced: flags must be real ``bool``, the phase a plain ``int`` (``bool`` rejected), and type
    and status strings must equal their literals.
    """
    if not isinstance(raw, dict):
        return False
    gm = raw.get("game_mode")
    if not isinstance(gm, dict):
        return False

    if gm.get("status") != REQUIRED_STATUS:
        return False
    if gm.get("reason") is not None:
        return False

    if gm.get("manager_present") is not True:
        return False
    if gm.get("in_game_mode_present") is not True:
        return False

    if gm.get("manager_type") != REQUIRED_MANAGER_TYPE:
        return False
    if gm.get("in_game_mode_type") != REQUIRED_IN_GAME_MODE_TYPE:
        return False

    if gm.get("is_in_gameplay") is not True:
        return False
    if gm.get("is_playable") is not True:
        return False
    if gm.get("is_mode_transition_requested") is not False:
        return False

    # bool is an int subclass: ``True == 1`` must not pass as a phase number.
    phase = gm.get("current_phase")
    if not is_strict_int(phase) or phase != REQUIRED_PHASE:
        return False

    if gm.get("phase_type") != REQUIRED_PHASE_TYPE:
        return False

    return True


def _adjacent_same_boot(
    previous: Optional["ObserverSnapshot"], current: "ObserverSnapshot"
) -> bool:
    """True iff ``previous`` and ``current`` are an adjacent (+1), same-boot step."""
    if previous is None:
        return False

    if not isinstance(previous.boot_id, str) or not previous.boot_id:
        return False
    if not isinstance(current.boot_id, str) or not current.boot_id:
        return False
    if previous.boot_id != current.boot_id:
        return False

    # A gap, regression or repeat is untrusted.
    prev_seq = previous.sequence
    cur_seq = current.sequence
    if not is_strict_int(prev_seq) or not is_strict_int(cur_seq):
        return False
    if prev_seq < 0 or cur_seq < 0:
        return False
    if cur_seq != prev_seq + 1:
        return False

    return True


def is_mode_qualified_pair(
    previous: Optional["ObserverSnapshot"], current: "ObserverSnapshot"
) -> bool:
    """True iff ``previous`` and ``current`` are an adjacent same-boot step and both are mode-qualified.

    ``previous`` None gives False (no baseline). A paused snapshot qualifies on purpose; only loading steps,
    where both sides are not in gameplay, are excluded.
    """
    if previous is None or current is None or not _adjacent_same_boot(previous, current):
        return False
    return is_mode_qualified(previous.raw) and is_mode_qualified(current.raw)
