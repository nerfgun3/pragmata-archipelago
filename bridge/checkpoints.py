"""Strict parser and newly-released differ for the observer's opt-in ``checkpoints`` block.

Producer: ``lua/autorun/pragmata_ap/checkpoints_observer.lua``; consumer: the checkpoint check source. Shape::

    {"schema": "pragmata.checkpoints/1", "known": bool, "version": int|null,
     "read_sequence": int, "reads": int, "error_count": int,
     "released_total": int|null, "released": [uint32, ...],   # strictly ascending, <= 512
     "last_access_id": uint32|null,
     "last_error": str(<=256)|null}   # optional key

``known`` false means the read failed (everything null or empty). ``read_sequence`` is the poll that read the block.
The differ treats the first known read as a baseline and PARKs non-gameplay pairs, discontinuity (an id
disappeared: title reload or another save) and bulk (more than ``max_changes`` new ids: a load). Never sends or
grants anything.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, is_mode_qualified, is_same_boot_step, is_strict_int

__all__ = [
    "SCHEMA", "BLOCK_KEY", "LOG", "PARK", "MAX_IDS", "CheckpointsError", "CheckpointsBlock",
    "StepResult", "parse_checkpoints", "block_from_snapshot", "is_fresh", "diff_checkpoints",
]

SCHEMA = "pragmata.checkpoints/1"
BLOCK_KEY = "checkpoints"
MAX_IDS = 512  # Keep equal to MAX_IDS in checkpoints_observer.lua.
UINT32_MAX = 0xFFFFFFFF
INT32_MAX = 0x7FFFFFFF
SEQ_MAX = 2**53 - 1
LOG = "LOG"
PARK = "PARK"
_REQUIRED_KEYS = frozenset({"schema", "known", "version", "read_sequence", "reads", "error_count",
                            "released_total", "released", "last_access_id"})
_BLOCK_KEYS = _REQUIRED_KEYS | {"last_error"}
MAX_ERROR_LEN = 256


class CheckpointsError(ValueError):
    """A ``checkpoints`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class CheckpointsBlock:
    known: bool
    version: Optional[int]
    read_sequence: int
    reads: int
    error_count: int
    released_total: Optional[int]
    released: tuple[int, ...]
    last_access_id: Optional[int]
    last_error: Optional[str] = None


def parse_checkpoints(raw: Any) -> CheckpointsBlock:
    """Strictly validate one decoded block; raise :class:`CheckpointsError`."""
    if not isinstance(raw, dict) or not _REQUIRED_KEYS <= set(raw) <= _BLOCK_KEYS:
        raise CheckpointsError("checkpoints must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise CheckpointsError(f"checkpoints schema must be {SCHEMA!r}")
    if not isinstance(raw["known"], bool):
        raise CheckpointsError("checkpoints.known must be a bool")
    known = raw["known"]
    seq = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "checkpoints.read_sequence", CheckpointsError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "checkpoints.reads", CheckpointsError)
    errors = bounded_int(raw["error_count"], 0, SEQ_MAX, "checkpoints.error_count", CheckpointsError)
    last_error = raw.get("last_error")
    if last_error is not None and (not isinstance(last_error, str)
                                   or len(last_error) > MAX_ERROR_LEN):
        raise CheckpointsError(f"checkpoints.last_error must be a string of <= {MAX_ERROR_LEN}")
    ids = raw["released"]
    if not isinstance(ids, list) or len(ids) > MAX_IDS:
        raise CheckpointsError(f"checkpoints.released must be a list of <= {MAX_IDS}")
    last = raw["last_access_id"]
    last = None if last is None else bounded_int(last, 0, UINT32_MAX, "checkpoints.last_access_id", CheckpointsError)
    if not known:
        if (raw["version"] is not None or raw["released_total"] is not None or ids
                or last is not None):
            raise CheckpointsError("unknown checkpoints must be empty and null-valued")
        return CheckpointsBlock(False, None, seq, reads, errors, None, (), None, last_error)
    version = None if raw["version"] is None else bounded_int(raw["version"], 0, INT32_MAX,
                                                       "checkpoints.version", CheckpointsError)
    total = bounded_int(raw["released_total"], 0, MAX_IDS, "checkpoints.released_total", CheckpointsError)
    if total != len(ids):
        raise CheckpointsError("checkpoints.released_total disagrees with released")
    prev = -1
    for idx, v in enumerate(ids):
        v = bounded_int(v, 0, UINT32_MAX, f"checkpoints.released[{idx}]", CheckpointsError)
        if v <= prev:
            raise CheckpointsError("checkpoints.released must be strictly ascending")
        prev = v
    return CheckpointsBlock(True, version, seq, reads, errors, total, tuple(ids), last, last_error)


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[CheckpointsBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_checkpoints(raw)
    except CheckpointsError:
        return None


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    """True iff the snapshot carries a valid block that its own poll really read."""
    block = block_from_snapshot(snapshot)
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]            # untrusted_current | stale_block | no_baseline | None
    action: str                       # LOG | PARK
    reason: str                       # "ok" or the park reason
    released: tuple[int, ...]         # newly released ids (ascending)
    mode_qualified: bool
    discontinuity: bool
    bulk: bool


def _skip(reason: str) -> StepResult:
    return StepResult(reason, PARK, reason, (), False, False, False)


def diff_checkpoints(previous: Optional[ObserverSnapshot], current: ObserverSnapshot, *,
                     max_changes: int = 3) -> StepResult:
    """Newly released checkpoint ids between two fresh-read snapshots (pure).

    The first known read (``previous`` None / unknown) is only a baseline (``no_baseline``).
    Newly released ids are still reported when PARKed (logging).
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
        return _skip("no_baseline")
    qualified = (is_same_boot_step(previous, current) and is_mode_qualified(previous.raw)
                 and is_mode_qualified(current.raw))
    pset, cset = set(prev.released), set(cur.released)
    new = tuple(sorted(cset - pset))
    discontinuity = bool(pset - cset)
    bulk = len(new) > max_changes
    if not qualified:
        reason = "not_mode_qualified"
    elif discontinuity:
        reason = "state_discontinuity"
    elif bulk:
        reason = "bulk_change"
    else:
        reason = "ok"
    return StepResult(None, LOG if reason == "ok" else PARK, reason, new, qualified,
                      discontinuity, bulk)
